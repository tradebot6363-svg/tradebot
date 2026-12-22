"""
src/execution/order_manager.py
Idempotent order execution and lifecycle management (entry, exchange SL, trailing modify, exit).
"""
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Awaitable, Callable, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from src.brokers.base import IBrokerAdapter
from src.brokers.models import (
    BrokerOrderRequest, BrokerOrderSide, BrokerOrderStatus, BrokerOrderType, OrderStatusInfo,
)
from src.core.charges import round_to_tick
from src.storage.models import Order
from src.storage.repository import FillRepository, OrderRepository

logger = logging.getLogger("TradeBot.OrderManager")


@dataclass
class PlacedOrder:
    broker_order_id: str
    db_id: int
    status: BrokerOrderStatus


class OrderExecutionManager:
    def __init__(self, broker: IBrokerAdapter, max_retries: int = 3, retry_delay_ms: int = 250,
                 trading_mode: str = "PAPER", broker_name: str = "UNKNOWN"):
        self.broker = broker
        self.max_retries = max(1, max_retries)
        self.retry_delay = retry_delay_ms / 1000.0
        self.trading_mode = trading_mode.upper()
        self.broker_name = broker_name.upper()
        self.lease_validator = None
        self.on_ambiguous_submission = None
        self.entry_window_open = None

    def _lock_on_ambiguity(self) -> None:
        if self.on_ambiguous_submission is not None:
            self.on_ambiguous_submission()

    def configure_lease(self, lease_validator) -> None:
        self.lease_validator = lease_validator

    async def _validate_lease(self) -> bool:
        if self.lease_validator is None:
            return True
        try:
            return bool(await self.lease_validator())
        except Exception:
            return False

    # ------------------------------------------------------------------ helpers
    async def _submit(self, session: AsyncSession, key: str, trading_date: str, purpose: str, symbol: str,
                      side: BrokerOrderSide, qty: int, req: BrokerOrderRequest, order_type_label: str,
                      attempts: int, trigger_window_start: Optional[str] = None,
                      trigger_window_end: Optional[str] = None,
                      pre_dispatch: Optional[Callable[[], Awaitable[Optional[str]]]] = None) -> Optional[PlacedOrder]:
        if not await self._validate_lease():
            logger.critical("Broker submission blocked: engine lease/fencing token is no longer current")
            return None
        db_order = await OrderRepository.save_order(session, Order(
            idempotency_key=key, trading_date=trading_date, instrument_symbol=symbol, order_purpose=purpose,
            side=side.value, quantity=qty, order_type=order_type_label, limit_price=req.price,
            trigger_price=req.trigger_price, status="SUBMITTED", trading_mode=self.trading_mode,
            broker_name=self.broker_name, exchange=req.exchange,
            trigger_window_start=trigger_window_start, trigger_window_end=trigger_window_end))
        # A transport exception is ambiguous: the broker may have accepted the order.
        # Persist UNKNOWN and NEVER automatically resubmit it. Reconcile by broker order book.
        res = None
        for attempt in range(1, attempts + 1):
            if purpose == "ENTRY" and self.entry_window_open is not None and not self.entry_window_open():
                await OrderRepository.update_order_status(session, db_order.id, "REJECTED", error_msg="Entry window ended before submission")
                logger.warning("Entry submission suppressed because the trading window ended")
                return None
            if purpose == "ENTRY" and pre_dispatch is not None:
                try:
                    reason = await pre_dispatch()
                except Exception as exc:
                    reason = f"Dispatch validation failed: {type(exc).__name__}"
                if reason:
                    try:
                        await OrderRepository.update_order_status(session, db_order.id, "REJECTED", error_msg=reason)
                    except Exception:
                        self._lock_on_ambiguity()
                        raise
                    logger.warning("Entry dispatch suppressed: %s", reason)
                    return None
            try:
                res = await self.broker.place_order(req)
            except Exception as exc:
                self._lock_on_ambiguity()
                await OrderRepository.update_order_status(session, db_order.id, "UNKNOWN", error_msg=str(exc))
                logger.critical("Ambiguous %s placement for key=%s; automatic retry suppressed: %s", purpose, key, exc)
                return None
            if res.status == BrokerOrderStatus.UNKNOWN or (res.status != BrokerOrderStatus.REJECTED and not res.order_id):
                self._lock_on_ambiguity()
                await OrderRepository.update_order_status(session, db_order.id, "UNKNOWN", error_msg=res.message or "Missing broker order ID")
                logger.critical("Ambiguous %s placement for key=%s; automatic retry suppressed", purpose, key)
                return None
            if res.status != BrokerOrderStatus.REJECTED:
                break
            logger.warning(f"{purpose} order attempt {attempt}/{attempts} rejected: {res.message}")
            if attempt < attempts:
                await asyncio.sleep(self.retry_delay)
        if res.status == BrokerOrderStatus.REJECTED:
            await OrderRepository.update_order_status(session, db_order.id, "REJECTED", error_msg=res.message)
            return None
        status = ("FILLED" if res.status == BrokerOrderStatus.COMPLETE else
                  "PARTIALLY_FILLED" if res.status == BrokerOrderStatus.PARTIALLY_FILLED else
                  "TRIGGER_PENDING" if res.status == BrokerOrderStatus.TRIGGER_PENDING or req.order_type in (BrokerOrderType.SL_LIMIT, BrokerOrderType.SL_MARKET) else "SUBMITTED")
        try:
            await OrderRepository.update_order_status(session, db_order.id, status, broker_order_id=res.order_id)
        except Exception:
            # The order may exist at the broker even when its acknowledgement could not be saved.
            self._lock_on_ambiguity()
            logger.exception("Could not persist broker acknowledgement for %s; reconciliation required", purpose)
            raise
        return PlacedOrder(res.order_id, db_order.id, res.status)

    # ------------------------------------------------------------------ entry
    async def execute_entry(self, session: AsyncSession, trading_date: str, symbol: str, quantity: int,
                            order_type_str: str, trigger_ltp: Decimal, buffer_points: Decimal,
                            exchange: str, max_entries: Optional[int] = None,
                            tick: Decimal = Decimal("0.05"), window_start: Optional[str] = None,
                            window_end: Optional[str] = None,
                            pre_dispatch: Optional[Callable[[], Awaitable[Optional[str]]]] = None) -> Optional[PlacedOrder]:
        """
        Safety net behind EntryGuard: refuses when the DB already holds an active/filled
        entry order for the current trigger window (max 1 trade per window), or when an
        explicit daily max_entries cap is supplied and reached.
        """
        if window_start and window_end:
            if await OrderRepository.has_entry_for_window(session, trading_date, window_start, window_end):
                logger.warning(
                    "Idempotency guard: window %s-%s already has an entry on %s; skipping.",
                    window_start, window_end, trading_date,
                )
                return None
        if max_entries is not None and await OrderRepository.count_entry_orders(session, trading_date) >= max_entries:
            logger.warning("Idempotency guard: entry limit already reached for %s; skipping.", trading_date)
            return None
        seq = await OrderRepository.count_entry_orders(session, trading_date, include_rejected=True) + 1
        if order_type_str == "LIMIT_BUFFER":
            otype, price = BrokerOrderType.LIMIT, round_to_tick(trigger_ltp + buffer_points, tick)
        else:
            otype, price = BrokerOrderType.MARKET, None
        req = BrokerOrderRequest(tradingsymbol=symbol, exchange=exchange, transaction_type=BrokerOrderSide.BUY,
                                 quantity=quantity, order_type=otype, price=price, tag="tradebot_entry")
        return await self._submit(session, f"{trading_date}_ENTRY_{seq}", trading_date, "ENTRY", symbol,
                                  BrokerOrderSide.BUY, quantity, req, order_type_str, self.max_retries,
                                  trigger_window_start=window_start, trigger_window_end=window_end,
                                  pre_dispatch=pre_dispatch)

    # ------------------------------------------------------------------ exchange stop-loss
    async def place_exchange_stop_loss(self, session: AsyncSession, trading_date: str, entry_ref: int, symbol: str,
                                       quantity: int, trigger_sl_price: Decimal, exchange: str,
                                       limit_buffer: Decimal = Decimal("1.0"),
                                       tick: Decimal = Decimal("0.05")) -> Optional[PlacedOrder]:
        # Idempotency barrier: never submit a second protective order while an earlier
        # SL for this position is pending, partially filled, or has an ambiguous outcome.
        unresolved = await OrderRepository.find_unresolved_sl(session, trading_date, entry_ref, symbol)
        if unresolved is not None:
            logger.critical("Protective SL submission suppressed: unresolved prior SL order id=%s status=%s",
                             unresolved.broker_order_id, unresolved.status)
            return None
        trigger = round_to_tick(trigger_sl_price, tick)
        limit = max(tick, round_to_tick(trigger - limit_buffer, tick))
        req = BrokerOrderRequest(tradingsymbol=symbol, exchange=exchange, transaction_type=BrokerOrderSide.SELL,
                                 quantity=quantity, order_type=BrokerOrderType.SL_LIMIT, price=limit,
                                 trigger_price=trigger, tag="tradebot_sl")
        seq = await OrderRepository.count_orders_with_prefix(session, f"{trading_date}_SL_{entry_ref}_") + 1
        return await self._submit(session, f"{trading_date}_SL_{entry_ref}_{seq}", trading_date, "STOP_LOSS", symbol,
                                  BrokerOrderSide.SELL, quantity, req, "SL_LIMIT", self.max_retries)

    async def modify_exchange_stop_loss(self, session: AsyncSession, sl_order: PlacedOrder, new_sl_price: Decimal,
                                        limit_buffer: Decimal = Decimal("1.0"), tick: Decimal = Decimal("0.05")) -> bool:
        if not await self._validate_lease():
            return False
        trigger = round_to_tick(new_sl_price, tick)
        limit = max(tick, round_to_tick(trigger - limit_buffer, tick))
        try:
            ok = await self.broker.modify_order(order_id=sl_order.broker_order_id, price=limit, trigger_price=trigger)
        except Exception as exc:
            logger.warning("Exchange SL %s modify failed (%s)", sl_order.broker_order_id, type(exc).__name__)
            return False
        if ok:
            from sqlalchemy import update
            await session.execute(update(Order).where(Order.id == sl_order.db_id).values(limit_price=limit, trigger_price=trigger))
            await session.commit()
            logger.info("Exchange SL %s ratcheted -> trigger %s", sl_order.broker_order_id, trigger)
        return ok

    # ------------------------------------------------------------------ exit
    async def place_exit(self, session: AsyncSession, trading_date: str, entry_ref: int, symbol: str, quantity: int,
                         exchange: str, reason: str, reference_bid: Decimal,
                         limit_buffer: Decimal = Decimal("1.0"), tick: Decimal = Decimal("0.05")) -> Optional[PlacedOrder]:
        """Submit a marketable LIMIT exit; caller owns quote freshness and residual reconciliation."""
        prefix = f"{trading_date}_EXIT_{entry_ref}_"
        unresolved = await OrderRepository.find_unresolved_order(session, prefix)
        if unresolved:
            logger.critical("Unresolved exit order %s blocks a second exit submission", unresolved.id)
            return None
        seq = await OrderRepository.count_orders_with_prefix(session, prefix) + 1
        price = max(tick, round_to_tick(reference_bid - limit_buffer, tick))
        req = BrokerOrderRequest(tradingsymbol=symbol, exchange=exchange, transaction_type=BrokerOrderSide.SELL,
                                 quantity=quantity, order_type=BrokerOrderType.LIMIT, price=price,
                                 tag="tradebot_exit")
        return await self._submit(session, f"{trading_date}_EXIT_{entry_ref}_{seq}", trading_date, "EXIT", symbol,
                                  BrokerOrderSide.SELL, quantity, req, "LIMIT", 1)

    # ------------------------------------------------------------------ status / cancel
    async def sync_order(self, session: AsyncSession, placed: PlacedOrder, now: datetime) -> OrderStatusInfo:
        """Poll the broker, mirror status into the DB, record the fill once."""
        try:
            info = await self.broker.get_order_status(placed.broker_order_id)
        except Exception as exc:
            self._lock_on_ambiguity()
            logger.error("Order status unavailable for %s: %s", placed.broker_order_id, type(exc).__name__)
            info = OrderStatusInfo(placed.broker_order_id, BrokerOrderStatus.UNKNOWN, message="Broker order status unavailable")
        mapped = {BrokerOrderStatus.COMPLETE: "FILLED", BrokerOrderStatus.CANCELLED: "CANCELLED",
                  BrokerOrderStatus.REJECTED: "REJECTED", BrokerOrderStatus.TRIGGER_PENDING: "TRIGGER_PENDING",
                  BrokerOrderStatus.PARTIALLY_FILLED: "PARTIALLY_FILLED", BrokerOrderStatus.UNKNOWN: "UNKNOWN"
                  }.get(info.status, "SUBMITTED")
        await OrderRepository.update_order_status(
            session, placed.db_id, mapped,
            error_msg=info.message if mapped == "REJECTED" else None,
            filled_quantity=info.filled_qty if info.filled_qty else None,
            average_fill_price=info.average_price if info.average_price is not None else None,
        )
        if info.filled_qty and info.average_price is not None:
            await FillRepository.save_cumulative_delta(session, placed.db_id, now, info.filled_qty, info.average_price)
        if info.status == BrokerOrderStatus.COMPLETE:
            placed.status = BrokerOrderStatus.COMPLETE
        elif info.status == BrokerOrderStatus.PARTIALLY_FILLED:
            placed.status = BrokerOrderStatus.PARTIALLY_FILLED
        return info

    async def cancel(self, session: AsyncSession, placed: Optional[PlacedOrder]) -> bool:
        if placed is None:
            return False
        if not await self._validate_lease():
            return False
        try:
            # A cancellation acknowledgement is not a terminal broker status.
            # sync_order records CANCELLED only after a status query confirms it.
            return await self.broker.cancel_order(placed.broker_order_id)
        except Exception as exc:
            self._lock_on_ambiguity()
            logger.error("Cancellation outcome unknown for %s: %s", placed.broker_order_id, type(exc).__name__)
            return False
