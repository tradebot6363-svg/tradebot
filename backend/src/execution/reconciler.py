"""Fail-closed reconciliation of persisted positions/orders against the broker.

No broker/API exception is interpreted as an empty account. Any ambiguity blocks new entries.
"""
from typing import Any, Dict
import logging
from collections import defaultdict
from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.brokers.base import IBrokerAdapter
from src.brokers.models import BrokerOrderStatus, BrokerPosition
from src.storage.models import Position, Order
from src.storage.repository import OrderRepository

logger = logging.getLogger("TradeBot.Reconciler")
ACTIVE_BROKER_STATES = {BrokerOrderStatus.OPEN, BrokerOrderStatus.TRIGGER_PENDING,
                        BrokerOrderStatus.PARTIALLY_FILLED, BrokerOrderStatus.UNKNOWN}
ACTIVE_DB_STATES = {"PENDING", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED", "TRIGGER_PENDING", "TRIGGERED"}


class StartupReconciler:
    def __init__(self, broker: IBrokerAdapter):
        self.broker = broker

    async def reconcile(self, session: AsyncSession, trading_date: str, underlying: str = "NIFTY", trading_mode: str | None = None) -> Dict[str, Any]:
        # Both calls must succeed. Empty lists are only accepted after explicit successful API responses.
        raw_positions = await self.broker.get_positions()
        raw_orders = await self.broker.get_order_book()
        prefix = underlying.upper()
        raw_positions = [p for p in raw_positions if p.quantity and p.tradingsymbol.upper().startswith(prefix)]
        broker_orders = [o for o in raw_orders if o.tradingsymbol.upper().startswith(prefix)]
        position_query = select(Position).where(Position.status == "OPEN", Position.symbol.ilike(f"{prefix}%"))
        order_query = select(Order).where(Order.instrument_symbol.ilike(f"{prefix}%"), Order.status.in_(ACTIVE_DB_STATES))
        if trading_mode:
            position_query = position_query.where(Position.trading_mode == trading_mode.upper())
            order_query = order_query.where(Order.trading_mode == trading_mode.upper())
        # Include unresolved orders from earlier sessions: a crash can leave a live broker order
        # even when its local submission date is not today's date.
        db_positions = list((await session.execute(position_query)).scalars().all())
        db_orders = list((await session.execute(order_query)).scalars().all())

        # Broker APIs can return multiple product/segment rows for one contract. Aggregate signed
        # net quantity instead of silently overwriting one row in a dict comprehension.
        grouped_broker = defaultdict(list)
        for position in raw_positions:
            grouped_broker[(position.exchange.upper(), position.tradingsymbol.upper())].append(position)
        broker_by_key = {}
        for key, rows in grouped_broker.items():
            quantity = sum(int(row.quantity) for row in rows)
            if quantity == 0:
                continue
            weight = sum((Decimal(abs(int(row.quantity))) for row in rows), Decimal("0"))
            average = (sum((Decimal(abs(int(row.quantity))) * Decimal(row.average_price) for row in rows), Decimal("0")) / weight) if weight else Decimal("0")
            broker_by_key[key] = BrokerPosition(
                tradingsymbol=rows[0].tradingsymbol, exchange=rows[0].exchange,
                instrument_token=rows[0].instrument_token, quantity=quantity,
                average_price=average, last_price=rows[-1].last_price,
                pnl=sum((Decimal(row.pnl) for row in rows), Decimal("0")),
            )

        grouped_db = defaultdict(list)
        for position in db_positions:
            grouped_db[(str(position.exchange or "NFO").upper(), position.symbol.upper())].append(position)
        duplicate_db_positions = [{"exchange": key[0], "symbol": key[1], "position_ids": [p.id for p in rows]}
                                  for key, rows in grouped_db.items() if len(rows) > 1]
        db_by_key = {key: rows[0] for key, rows in grouped_db.items() if len(rows) == 1}
        untracked = [p for key, p in broker_by_key.items() if key not in db_by_key]
        missing = [p for key, p in db_by_key.items() if key not in broker_by_key]
        quantity_mismatch = [{"symbol": key[1], "exchange": key[0], "broker_quantity": broker_by_key[key].quantity,
                              "db_quantity": db_by_key[key].quantity}
                             for key in broker_by_key.keys() & db_by_key.keys()
                             if broker_by_key[key].quantity != db_by_key[key].quantity]

        broker_order_ids = {str(o.order_id): o for o in broker_orders if o.order_id}
        local_by_broker_id = {str(o.broker_order_id): o for o in db_orders if o.broker_order_id}
        orphan_broker_orders = [o for oid, o in broker_order_ids.items()
                                if o.status in ACTIVE_BROKER_STATES and oid not in local_by_broker_id]
        missing_broker_orders = [o for oid, o in local_by_broker_id.items() if oid not in broker_order_ids]
        ambiguous_local_orders = [o for o in db_orders if not o.broker_order_id and o.status in ACTIVE_DB_STATES]
        mismatched_orders = []
        for oid in local_by_broker_id.keys() & broker_order_ids.keys():
            local, remote = local_by_broker_id[oid], broker_order_ids[oid]
            differences = []
            if remote.status not in ACTIVE_BROKER_STATES or remote.status == BrokerOrderStatus.UNKNOWN:
                differences.append("broker order is terminal or unknown")
            if local.instrument_symbol.upper() != remote.tradingsymbol.upper():
                differences.append("symbol")
            if local.exchange and local.exchange.upper() != remote.exchange.upper():
                differences.append("exchange")
            if local.side.upper() != remote.transaction_type.value:
                differences.append("side")
            if int(local.quantity) != int(remote.quantity):
                differences.append("quantity")
            if differences:
                mismatched_orders.append({"order_id": oid, "differences": differences})

        # A live position may have exactly one active protective SL. More than one can over-exit.
        active_sl_by_symbol = defaultdict(list)
        for o in broker_orders:
            if o.status in ACTIVE_BROKER_STATES and o.transaction_type.value == "SELL":
                if o.trigger_price is not None:
                    active_sl_by_symbol[(o.exchange.upper(), o.tradingsymbol.upper())].append(o)
        duplicate_protective_orders = [
            {"exchange": key[0], "symbol": key[1], "order_ids": [x.order_id for x in rows]}
            for key, rows in active_sl_by_symbol.items() if len(rows) > 1 and key in broker_by_key
        ]

        active_broker_orders = [o for o in broker_orders if o.status in ACTIVE_BROKER_STATES]
        # Return one canonical net position per exchange/contract. Keep the raw rows
        # separately for diagnostics; consumers must never infer flatness from an
        # uninitialised variable or silently discard offsetting broker rows.
        broker_positions = list(broker_by_key.values())
        mismatch = bool(untracked or missing or quantity_mismatch or orphan_broker_orders or
                        missing_broker_orders or ambiguous_local_orders or mismatched_orders or duplicate_protective_orders or duplicate_db_positions)
        status = "RECONCILIATION_MISMATCH" if mismatch else (
            "RECONCILED_FLAT" if not broker_positions and not db_positions and not active_broker_orders and not db_orders
            else "RECONCILED_TRACKED")
        logger.info("Reconciliation %s positions broker=%d db=%d orders broker=%d db=%d",
                    status, len(broker_positions), len(db_positions), len(broker_orders), len(db_orders))
        return {
            "status": status,
            "entries_today": await OrderRepository.count_entry_orders(session, trading_date),
            "broker_positions": broker_positions, "raw_broker_positions": raw_positions,
            "db_positions": db_positions,
            "broker_orders": broker_orders, "active_broker_orders": active_broker_orders, "db_orders": db_orders,
            "untracked_broker_positions": untracked, "db_positions_missing_at_broker": missing,
            "quantity_mismatches": quantity_mismatch,
            "orphan_broker_orders": orphan_broker_orders,
            "missing_broker_orders": missing_broker_orders,
            "ambiguous_local_orders": ambiguous_local_orders,
            "mismatched_orders": mismatched_orders,
            "duplicate_protective_orders": duplicate_protective_orders,
            "duplicate_db_positions": duplicate_db_positions,
            "reconciled_at": trading_date,
        }
