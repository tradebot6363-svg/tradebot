"""
src/storage/repository.py
Database repository operations for settings versions, daily snapshots, orders, and logs.
"""
from datetime import datetime, timezone
from typing import Optional, List
from decimal import Decimal
from sqlalchemy import select, update, desc, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from src.storage.models import (
    SettingsVersion, DailySnapshot, MarketOpenPrice,
    Order, Fill, Position, EventLog, KillSwitchLog, StrikePoolState, PositionExitAllocation, PnLDaily
)

class SettingsRepository:
    @staticmethod
    async def get_latest_version(session: AsyncSession) -> Optional[SettingsVersion]:
        stmt = select(SettingsVersion).order_by(desc(SettingsVersion.version_number)).limit(1)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    @staticmethod
    async def create_new_version(
        session: AsyncSession,
        reference_spot: Decimal,
        reference_ce_avg: Decimal,
        reference_pe_avg: Decimal,
        lots: int,
        stop_loss_value: Decimal,
        target_value: Decimal,
        change_summary: str = "",
        created_by: str = "user",
        exchange: str = "NFO",
        underlying: str = "NIFTY",
        strike_selection_rule: str = "ATM",
        strike_step: int = 50,
        trigger_window_start: str = "09:15",
        trigger_window_end: str = "09:20",
        max_trades_per_day: int = 1,
        commit: bool = True
    ) -> SettingsVersion:
        latest = await SettingsRepository.get_latest_version(session)
        new_version_num = (latest.version_number + 1) if latest else 1
        if latest is not None:
            latest.is_active = False

        new_ver = SettingsVersion(
            version_number=new_version_num,
            reference_spot=reference_spot,
            reference_ce_avg=reference_ce_avg,
            reference_pe_avg=reference_pe_avg,
            lots=lots,
            stop_loss_value=stop_loss_value,
            target_value=target_value,
            change_summary=change_summary,
            created_by=created_by,
            exchange=exchange,
            underlying=underlying,
            strike_selection_rule=strike_selection_rule,
            strike_step=strike_step,
            trigger_window_start=trigger_window_start,
            trigger_window_end=trigger_window_end,
            max_trades_per_day=max(1, int(max_trades_per_day)),
            mode=__import__("config.settings", fromlist=["global_settings"]).global_settings.TRADE_MODE,
            is_active=True
        )
        session.add(new_ver)
        await session.flush()
        if commit:
            await session.commit()
            await session.refresh(new_ver)
        return new_ver

class DailySnapshotRepository:
    @staticmethod
    async def get_snapshot_for_date(session: AsyncSession, trading_date: str) -> Optional[DailySnapshot]:
        stmt = select(DailySnapshot).where(DailySnapshot.trading_date == trading_date)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    @staticmethod
    async def save_snapshot(session: AsyncSession, snapshot: DailySnapshot) -> DailySnapshot:
        session.add(snapshot)
        await session.commit()
        await session.refresh(snapshot)
        return snapshot

class OrderRepository:
    @staticmethod
    async def save_order(session: AsyncSession, order: Order) -> Order:
        session.add(order)
        await session.commit()
        await session.refresh(order)
        return order

    @staticmethod
    async def get_order_by_idempotency_key(session: AsyncSession, key: str) -> Optional[Order]:
        stmt = select(Order).where(Order.idempotency_key == key)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    @staticmethod
    async def list_orders(session: AsyncSession, trading_date: Optional[str] = None, limit: int = 200) -> List[Order]:
        stmt = select(Order).order_by(desc(Order.id)).limit(limit)
        if trading_date:
            stmt = stmt.where(Order.trading_date == trading_date)
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def find_open_sl(session: AsyncSession, trading_date: str, symbol: str) -> Optional[Order]:
        stmt = select(Order).where(
            Order.trading_date == trading_date, Order.instrument_symbol == symbol,
            Order.order_purpose == "STOP_LOSS", Order.status.in_(["PENDING", "TRIGGER_PENDING", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED"])
        ).order_by(desc(Order.id)).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def find_unresolved_sl(session: AsyncSession, trading_date: str, entry_ref: int, symbol: str) -> Optional[Order]:
        stmt = select(Order).where(
            Order.trading_date == trading_date, Order.instrument_symbol == symbol,
            Order.order_purpose == "STOP_LOSS",
            Order.idempotency_key.like(f"{trading_date}_SL_{entry_ref}_%"),
            Order.status.in_(["PENDING", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED", "TRIGGER_PENDING"])
        ).order_by(desc(Order.id)).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def count_orders_with_prefix(session: AsyncSession, prefix: str) -> int:
        stmt = select(func.count()).select_from(Order).where(Order.idempotency_key.like(prefix + "%"))
        return int((await session.execute(stmt)).scalar_one())

    @staticmethod
    async def find_unresolved_order(session: AsyncSession, prefix: str) -> Optional[Order]:
        stmt = select(Order).where(
            Order.idempotency_key.like(prefix + "%"),
            Order.status.in_(["PENDING", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED", "TRIGGER_PENDING"])
        ).order_by(desc(Order.id)).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def count_entry_orders(session: AsyncSession, trading_date: str, include_rejected: bool = False) -> int:
        stmt = select(func.count()).select_from(Order).where(
            Order.trading_date == trading_date, Order.order_purpose == "ENTRY")
        if not include_rejected:
            stmt = stmt.where(Order.status != "REJECTED")
        return int((await session.execute(stmt)).scalar_one())

    @staticmethod
    async def list_entry_orders_for_date(session: AsyncSession, trading_date: str) -> List[Order]:
        stmt = select(Order).where(
            Order.trading_date == trading_date,
            Order.order_purpose == "ENTRY",
            Order.status != "REJECTED",
        ).order_by(Order.id)
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def has_entry_for_window(
        session: AsyncSession,
        trading_date: str,
        window_start: str,
        window_end: str,
    ) -> bool:
        """
        True if an ENTRY order (other than definitively REJECTED or unfilled CANCELLED)
        has already been recorded for (window_start, window_end) on trading_date.
        For legacy rows without trigger_window_* columns, falls back to submitted_at inside [start, end].
        """
        from datetime import timezone
        import zoneinfo
        from src.core.race_arbiter import RaceArbiter

        orders = await OrderRepository.list_entry_orders_for_date(session, trading_date)
        ist = zoneinfo.ZoneInfo("Asia/Kolkata")
        w_start = RaceArbiter._to_seconds(window_start)
        w_end = RaceArbiter._to_seconds(window_end)
        for o in orders:
            if o.status == "CANCELLED" and int(o.filled_quantity or 0) == 0:
                continue
            if o.trigger_window_start and o.trigger_window_end:
                if (RaceArbiter._to_seconds(o.trigger_window_start) < w_end
                        and w_start < RaceArbiter._to_seconds(o.trigger_window_end)):
                    return True
                continue
            if o.submitted_at is not None:
                sub_utc = o.submitted_at if o.submitted_at.tzinfo else o.submitted_at.replace(tzinfo=timezone.utc)
                sub = sub_utc.astimezone(ist)
                sub_sec = RaceArbiter._to_seconds(sub.strftime("%H:%M:%S"))
                if w_start <= sub_sec <= w_end:
                    return True
        return False

    @staticmethod
    async def update_order_status(
        session: AsyncSession,
        order_id: int,
        status: str,
        broker_order_id: Optional[str] = None,
        error_msg: Optional[str] = None,
        filled_quantity: Optional[int] = None,
        average_fill_price: Optional[Decimal] = None,
    ) -> None:
        values: Dict[str, Any] = {"status": status}
        if broker_order_id:
            values["broker_order_id"] = broker_order_id
        if error_msg:
            values["error_message"] = error_msg
        if filled_quantity is not None:
            values["filled_quantity"] = int(filled_quantity)
        if average_fill_price is not None:
            values["average_fill_price"] = average_fill_price

        stmt = update(Order).where(Order.id == order_id).values(**values)
        await session.execute(stmt)
        await session.commit()

class EventLogger:
    @staticmethod
    async def log_event(
        session: AsyncSession,
        level: str,
        category: str,
        event_name: str,
        details: Optional[str] = None,
        timestamp: Optional[datetime] = None,
    ) -> None:
        ts = timestamp
        if ts is None:
            ts = datetime.now(timezone.utc)
        elif ts.tzinfo is not None:
            ts = ts.astimezone(timezone.utc)
        evt = EventLog(
            timestamp=ts,
            level=level,
            category=category,
            event_name=event_name,
            details=details
        )
        session.add(evt)
        await session.commit()

    @staticmethod
    async def list_recent(session: AsyncSession, limit: int = 200) -> List[EventLog]:
        stmt = select(EventLog).order_by(desc(EventLog.id)).limit(max(1, int(limit)))
        return list((await session.execute(stmt)).scalars().all())



class FillRepository:
    @staticmethod
    async def cumulative_for_order(session: AsyncSession, order_id: int):
        stmt = select(func.coalesce(func.sum(Fill.filled_quantity), 0),
                      func.coalesce(func.sum(Fill.filled_quantity * Fill.fill_price), 0)).where(Fill.order_id == order_id)
        qty, value = (await session.execute(stmt)).one()
        qty = int(qty or 0)
        return qty, (Decimal(str(value or 0)) / qty if qty else Decimal("0"))

    @staticmethod
    async def save_cumulative_delta(session: AsyncSession, order_id: int, fill_time: datetime,
                                    cumulative_qty: int, cumulative_avg: Decimal) -> int:
        """Persist only the newly reported portion of a broker cumulative fill snapshot."""
        old_qty, old_avg = await FillRepository.cumulative_for_order(session, order_id)
        if cumulative_qty <= old_qty:
            return 0
        delta = cumulative_qty - old_qty
        delta_value = Decimal(cumulative_qty) * cumulative_avg - Decimal(old_qty) * old_avg
        delta_price = delta_value / Decimal(delta)
        session.add(Fill(order_id=order_id, broker_fill_id=f"cum:{order_id}:{cumulative_qty}",
                         fill_time=fill_time, filled_quantity=delta, fill_price=delta_price))
        await session.commit()
        return delta

    @staticmethod
    async def save_trade_fill(session: AsyncSession, *, order_id: int, broker_name: str,
                              account_key: str, broker_trade_id: str, fill_time: datetime,
                              filled_quantity: int, fill_price: Decimal, side: str,
                              product_type: str, actual_charges: Decimal | None = None,
                              charge_source: str = "PROVISIONAL") -> bool:
        """Apply an individual broker trade exactly once."""
        existing = await session.execute(select(Fill.id).where(Fill.broker_fill_id == broker_trade_id))
        if existing.scalar_one_or_none() is not None:
            return False
        try:
            session.add(Fill(
                order_id=order_id, broker_fill_id=broker_trade_id, broker_name=broker_name,
                account_key=account_key, fill_time=fill_time, filled_quantity=filled_quantity,
                fill_price=fill_price, side=side, product_type=product_type,
                actual_charges=actual_charges, charge_source=charge_source,
            ))
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return False
        return True


class PositionRepository:
    @staticmethod
    async def open_position(session: AsyncSession, **kw) -> Position:
        if "initial_quantity" not in kw:
            kw["initial_quantity"] = kw.get("quantity")
        pos = Position(status="OPEN", **kw)
        session.add(pos)
        await session.commit()
        await session.refresh(pos)
        return pos

    @staticmethod
    async def get_open(session: AsyncSession) -> Optional[Position]:
        stmt = select(Position).where(Position.status == "OPEN").order_by(desc(Position.id)).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def get_open_all(session: AsyncSession) -> List[Position]:
        """Return every open position in deterministic order for restart recovery."""
        stmt = select(Position).where(Position.status == "OPEN").order_by(Position.id)
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def update_quantity(session: AsyncSession, position_id: int, quantity: int) -> None:
        await session.execute(update(Position).where(Position.id == position_id).values(quantity=quantity))
        await session.commit()

    @staticmethod
    async def exit_allocation_basis(session: AsyncSession, position_id: int, broker_name: str,
                                   account_key: str, broker_order_id: str):
        prefix = f"order:{broker_order_id}:cum:%"
        rows = list((await session.execute(
            select(PositionExitAllocation).where(
                PositionExitAllocation.position_id == position_id,
                PositionExitAllocation.broker_name == broker_name,
                PositionExitAllocation.account_key == account_key,
                PositionExitAllocation.broker_trade_id.like(prefix),
            )
        )).scalars().all())
        quantity = sum(int(row.quantity) for row in rows)
        value = sum((Decimal(row.quantity) * Decimal(row.fill_price) for row in rows), Decimal("0"))
        return quantity, value

    @staticmethod
    async def apply_exit_cumulative(session: AsyncSession, position_id: int, broker_name: str,
                                    account_key: str, broker_order_id: str, cumulative_qty: int,
                                    cumulative_avg: Decimal, occurred_at: datetime,
                                    charges_for_delta: Decimal) -> int:
        """Idempotently apply a cumulative exit fill snapshot and reduce remaining quantity.

        Synthetic allocation identity is broker-order + cumulative-filled-quantity. This is
        safe for repeated cumulative snapshots; broker trade IDs should replace it when a
        broker supplies a complete trade-book feed.
        """
        row = (await session.execute(
            select(Position).where(Position.id == position_id).with_for_update()
        )).scalar_one()
        prefix = f"order:{broker_order_id}:cum:%"
        allocations = list((await session.execute(
            select(PositionExitAllocation).where(
                PositionExitAllocation.position_id == position_id,
                PositionExitAllocation.broker_name == broker_name,
                PositionExitAllocation.account_key == account_key,
                PositionExitAllocation.broker_trade_id.like(prefix),
            )
        )).scalars().all())
        applied_qty = sum(int(a.quantity) for a in allocations)
        applied_value = sum((Decimal(a.quantity) * Decimal(a.fill_price) for a in allocations), Decimal("0"))
        if cumulative_qty <= applied_qty:
            return 0
        delta_qty = int(cumulative_qty) - applied_qty
        if delta_qty > int(row.quantity):
            raise ValueError("Exit cumulative fill exceeds remaining local position quantity")
        cumulative_value = Decimal(cumulative_qty) * Decimal(cumulative_avg)
        delta_price = (cumulative_value - applied_value) / Decimal(delta_qty)
        gross = (delta_price - Decimal(row.entry_price)) * delta_qty
        allocation_id = f"order:{broker_order_id}:cum:{cumulative_qty}"
        session.add(PositionExitAllocation(
            position_id=position_id, broker_name=broker_name, account_key=account_key,
            broker_trade_id=allocation_id, quantity=delta_qty, fill_price=delta_price,
            charges=charges_for_delta, realized_gross=gross,
            realized_net=gross - charges_for_delta, occurred_at=occurred_at,
        ))
        row.quantity = int(row.quantity) - delta_qty
        row.gross_pnl = Decimal(row.gross_pnl or 0) + gross
        row.charges = Decimal(row.charges or 0) + charges_for_delta
        row.net_pnl = Decimal(row.gross_pnl) - Decimal(row.charges)
        await session.commit()
        return delta_qty

    @staticmethod
    async def update_risk(
        session: AsyncSession,
        position_id: int,
        stop_loss: Decimal,
        highest: Decimal,
        target_price: Optional[Decimal] = None,
    ) -> None:
        values = {"current_stop_loss": stop_loss, "highest_ltp_seen": highest}
        if target_price is not None:
            values["target_price"] = target_price
        await session.execute(update(Position).where(Position.id == position_id).values(**values))
        await session.commit()

    @staticmethod
    async def close_position(session: AsyncSession, position_id: int, exit_price: Decimal, exit_time: datetime,
                             reason: str, gross: Decimal, charges: Decimal) -> None:
        row = (await session.execute(select(Position).where(Position.id == position_id).with_for_update())).scalar_one()
        was_closed = row.status == "CLOSED"
        total_gross = Decimal(str(row.gross_pnl or 0)) + Decimal(str(gross))
        total_charges = Decimal(str(row.charges or 0)) + Decimal(str(charges))
        net = total_gross - total_charges
        await session.execute(update(Position).where(Position.id == position_id).values(
            status="CLOSED", exit_price=exit_price, exit_time=exit_time, exit_reason=reason,
            gross_pnl=total_gross, charges=total_charges, net_pnl=net))
        await session.flush()
        if not was_closed:
            await PnLDailyRepository.record_closed_trade(
                session,
                trading_date=row.trading_date,
                gross_pnl=total_gross,
                charges=total_charges,
                net_pnl=net,
            )
        await session.commit()

    @staticmethod
    async def list_closed(session: AsyncSession) -> List[Position]:
        stmt = select(Position).where(Position.status == "CLOSED").order_by(Position.entry_time)
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def list_interrupted(session: AsyncSession) -> List[Position]:
        stmt = select(Position).where(Position.status == "INTERRUPTED").order_by(Position.entry_time)
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def realized_net_today(session: AsyncSession, trading_date: str) -> Decimal:
        # Open positions can already contain realized P&L from partial exits.
        # Include their accumulated net_pnl as well as fully closed positions.
        stmt = select(func.coalesce(func.sum(Position.net_pnl), 0)).where(
            Position.trading_date == trading_date)
        return Decimal(str((await session.execute(stmt)).scalar_one()))


class MarketOpenRepository:
    @staticmethod
    async def save(session: AsyncSession, trading_date: str, captured_at: datetime, spot_open: Decimal, bias: str, note: str) -> None:
        existing = (await session.execute(select(MarketOpenPrice).where(MarketOpenPrice.trading_date == trading_date))).scalar_one_or_none()
        if existing:
            return                                     # the day's open is captured once and never rewritten
        session.add(MarketOpenPrice(trading_date=trading_date, captured_at=captured_at, spot_open=spot_open,
                                    ce_open=Decimal("0"), pe_open=Decimal("0"), determined_bias=bias, bias_rationale=note))
        await session.commit()

    @staticmethod
    async def get(session: AsyncSession, trading_date: str) -> Optional[MarketOpenPrice]:
        return (await session.execute(select(MarketOpenPrice).where(MarketOpenPrice.trading_date == trading_date))).scalar_one_or_none()


class StrikePoolRepository:
    """Database-authoritative persistence for the active CE/PE pool."""
    @staticmethod
    async def load(session: AsyncSession) -> Optional[StrikePoolState]:
        return (await session.execute(select(StrikePoolState).where(StrikePoolState.id == 1))).scalar_one_or_none()

    @staticmethod
    async def save(session: AsyncSession, config_json: str, updated_by: str = "user", commit: bool = True) -> StrikePoolState:
        row = await StrikePoolRepository.load(session)
        if row is None:
            row = StrikePoolState(id=1, version=1, config_json=config_json, updated_by=updated_by)
            session.add(row)
        else:
            row.version += 1
            row.config_json = config_json
            row.updated_by = updated_by
        await session.flush()
        if commit:
            await session.commit()
            await session.refresh(row)
        return row


class PnLDailyRepository:
    """Permanent daily realized P&L ledger preserved across 15-day history retention cleanups."""

    @staticmethod
    async def record_closed_trade(
        session: AsyncSession,
        trading_date: str,
        gross_pnl: Decimal,
        charges: Decimal,
        net_pnl: Decimal,
    ) -> PnLDaily:
        existing = (
            await session.execute(
                select(PnLDaily).where(PnLDaily.trading_date == trading_date).with_for_update()
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.total_trades = int(existing.total_trades or 0) + 1
            existing.gross_pnl = Decimal(str(existing.gross_pnl or 0)) + Decimal(str(gross_pnl))
            existing.total_charges = Decimal(str(existing.total_charges or 0)) + Decimal(str(charges))
            existing.net_pnl = Decimal(str(existing.net_pnl or 0)) + Decimal(str(net_pnl))
            await session.flush()
            return existing

        # First entry for this trading_date: aggregate any already-closed rows so pre-existing
        # positions on the same date are never dropped or double-counted.
        agg = (
            await session.execute(
                select(
                    func.count(Position.id),
                    func.coalesce(func.sum(Position.gross_pnl), 0),
                    func.coalesce(func.sum(Position.charges), 0),
                    func.coalesce(func.sum(Position.net_pnl), 0),
                ).where(Position.trading_date == trading_date, Position.status == "CLOSED")
            )
        ).one()
        count, sum_gross, sum_charges, sum_net = agg
        row = PnLDaily(
            trading_date=trading_date,
            total_trades=max(1, int(count or 0)),
            gross_pnl=Decimal(str(sum_gross)) if count else Decimal(str(gross_pnl)),
            total_charges=Decimal(str(sum_charges)) if count else Decimal(str(charges)),
            net_pnl=Decimal(str(sum_net)) if count else Decimal(str(net_pnl)),
        )
        session.add(row)
        await session.flush()
        return row

    @staticmethod
    async def backfill_missing_dates(session: AsyncSession) -> int:
        existing_dates = set(
            (await session.execute(select(PnLDaily.trading_date))).scalars().all()
        )
        stmt = (
            select(
                Position.trading_date,
                func.count(Position.id),
                func.coalesce(func.sum(Position.gross_pnl), 0),
                func.coalesce(func.sum(Position.charges), 0),
                func.coalesce(func.sum(Position.net_pnl), 0),
            )
            .where(Position.status == "CLOSED")
            .group_by(Position.trading_date)
        )
        rows = (await session.execute(stmt)).all()
        added = 0
        for trading_date, cnt, gross, chg, net in rows:
            if not trading_date or trading_date in existing_dates:
                continue
            session.add(
                PnLDaily(
                    trading_date=trading_date,
                    total_trades=int(cnt or 0),
                    gross_pnl=Decimal(str(gross)),
                    total_charges=Decimal(str(chg)),
                    net_pnl=Decimal(str(net)),
                )
            )
            added += 1
        if added:
            await session.commit()
        return added

    @staticmethod
    async def list_all(session: AsyncSession) -> List[PnLDaily]:
        stmt = select(PnLDaily).order_by(PnLDaily.trading_date)
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def delete_older_than(session: AsyncSession, cutoff_date: str) -> int:
        from sqlalchemy import delete
        res = await session.execute(delete(PnLDaily).where(PnLDaily.trading_date < cutoff_date))
        await session.commit()
        return res.rowcount or 0

    @staticmethod
    async def delete_all(session: AsyncSession) -> int:
        from sqlalchemy import delete
        res = await session.execute(delete(PnLDaily))
        await session.commit()
        return res.rowcount or 0
