"""
src/brokers/mock/paper_broker.py
Paper-trading broker: a small order-matching engine driven by LIVE quotes.

 * Market data (instruments, quotes) comes from a real data-source adapter -- no synthetic prices.
 * MARKET orders fill immediately at LTP +/- slippage.
 * LIMIT orders rest until the LTP crosses the limit.
 * SL / SL-M orders rest as TRIGGER_PENDING until the trigger is hit (they used to fill instantly,
   which closed the position the moment the protective stop was placed).
Call on_market_data() after every quote poll so resting orders are matched.
"""
import uuid
import asyncio
import logging
import json
from functools import wraps
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Iterable, List, Optional
from datetime import datetime, timezone

from config.settings import PaperEngineConfig
from src.brokers.base import IBrokerAdapter
from src.brokers.models import (
    BrokerOrderRequest, BrokerOrderResponse, BrokerOrderSide, BrokerOrderStatus, BrokerOrderType,
    BrokerPosition, InstrumentInfo, OrderStatusInfo, Quote, BrokerOrderSnapshot, BrokerTradeRecord,
)

logger = logging.getLogger("TradeBot.PaperBroker")

def _durable_operation(mutates=False):
    def decorate(fn):
        @wraps(fn)
        async def wrapped(self, *args, **kwargs):
            async with self._lock:
                await self._load()
                previous = self._snapshot() if mutates else None
                try:
                    result = await fn(self, *args, **kwargs)
                    if mutates and self._snapshot() != previous:
                        await self._save()
                    return result
                except BaseException:
                    if previous is not None:
                        self._restore(previous)
                    raise
        return wrapped
    return decorate


@dataclass
class _PaperOrder:
    request: BrokerOrderRequest
    status: BrokerOrderStatus
    triggered: bool = False
    filled_qty: int = 0
    average_price: Optional[Decimal] = None


class PaperBrokerAdapter(IBrokerAdapter):
    def __init__(self, config: PaperEngineConfig, data_source: Optional[IBrokerAdapter] = None,
                 starting_cash: Decimal = Decimal("500000.00"), session_factory=None, account_key: str = "PAPER_LOCAL"):
        self.config = config
        self.data_source = data_source
        self._orders: Dict[str, _PaperOrder] = {}
        self._positions: Dict[str, BrokerPosition] = {}
        self._cash = starting_cash
        self._last: Dict[str, Decimal] = {}
        self._session_factory = session_factory
        self._account_key = account_key
        self._loaded = session_factory is None
        self._lock = asyncio.Lock()
        self._persistence_uncertain = False

    def _snapshot(self) -> str:
        return json.dumps({"version": 1, "cash": str(self._cash), "orders": {
            oid: {"symbol": o.request.tradingsymbol, "exchange": o.request.exchange,
                  "side": o.request.transaction_type.value, "quantity": o.request.quantity,
                  "type": o.request.order_type.value, "price": str(o.request.price) if o.request.price is not None else None,
                  "trigger": str(o.request.trigger_price) if o.request.trigger_price is not None else None,
                  "tag": o.request.tag, "status": o.status.value, "triggered": o.triggered,
                  "filled": o.filled_qty, "average": str(o.average_price) if o.average_price is not None else None}
            for oid, o in self._orders.items()}, "positions": {
            key: {"symbol": p.tradingsymbol, "exchange": p.exchange, "token": p.instrument_token,
                  "quantity": p.quantity, "average": str(p.average_price), "last": str(p.last_price)}
            for key, p in self._positions.items()}})

    def _restore(self, raw: str) -> None:
        data = json.loads(raw)
        if data["version"] != 1:
            raise ValueError("Unsupported paper broker snapshot version")
        dec = lambda value: Decimal(value) if value is not None else None
        orders = {}
        for oid, o in data["orders"].items():
            req = BrokerOrderRequest(o["symbol"], o["exchange"], BrokerOrderSide(o["side"]),
                                     o["quantity"], BrokerOrderType(o["type"]), dec(o["price"]),
                                     dec(o["trigger"]), o["tag"])
            orders[oid] = _PaperOrder(req, BrokerOrderStatus(o["status"]), o["triggered"], o["filled"], dec(o["average"]))
        positions = {key: BrokerPosition(p["symbol"], p["exchange"], p["token"], p["quantity"],
                     Decimal(p["average"]), Decimal(p["last"]), Decimal("0")) for key, p in data["positions"].items()}
        self._cash, self._orders, self._positions = Decimal(data["cash"]), orders, positions

    async def _load(self) -> None:
        if self._persistence_uncertain:
            raise RuntimeError("Paper broker persistence is uncertain; restart and reconcile before trading")
        if not self._loaded:
            from src.storage.models import PaperBrokerState
            async with self._session_factory() as session:
                row = await session.get(PaperBrokerState, self._account_key)
                if row:
                    self._restore(row.snapshot)
            self._loaded = True

    async def _save(self) -> None:
        if self._session_factory is None:
            return
        from src.storage.models import PaperBrokerState
        try:
            async with self._session_factory() as session:
                row = await session.get(PaperBrokerState, self._account_key)
                if row is None:
                    session.add(PaperBrokerState(account_key=self._account_key, snapshot=self._snapshot()))
                else:
                    row.snapshot = self._snapshot()
                await session.commit()
        except BaseException:
            # A failed or interrupted commit can have succeeded at the database.
            # Do not trust either copy until a new process reloads and reconciles.
            self._persistence_uncertain = True
            raise

    # ---- market data is delegated to a real broker; nothing is invented ------------------
    async def authenticate(self) -> bool:
        async with self._lock:
            await self._load()
        return await self.data_source.authenticate() if self.data_source else False

    async def get_instruments(self, exchange: str = "NFO") -> List[InstrumentInfo]:
        return await self.data_source.get_instruments(exchange) if self.data_source else []

    def get_spot_instrument(self, underlying: str) -> Optional[InstrumentInfo]:
        return self.data_source.get_spot_instrument(underlying) if self.data_source else None

    async def get_quotes(self, instruments: Iterable[InstrumentInfo]) -> Dict[str, Quote]:
        return await self.data_source.get_quotes(instruments) if self.data_source else {}

    async def reconcile_market_data(self, instruments: Iterable[InstrumentInfo]) -> None:
        if self.data_source and hasattr(self.data_source, "reconcile_market_data"):
            await self.data_source.reconcile_market_data(instruments)

    def market_stream_status(self) -> dict:
        if self.data_source and hasattr(self.data_source, "market_stream_status"):
            return self.data_source.market_stream_status()
        return {"started": False, "connected": False, "subscribed_instruments": 0, "cached_ticks": 0}

    @_durable_operation()
    async def get_available_margin(self) -> Decimal:
        return self._cash

    # ---- matching --------------------------------------------------------------------------
    async def on_market_data(self, quotes: Dict[str, Quote]) -> None:
        async with self._lock:
            await self._load()
            previous = self._snapshot()
            try:
                for sym, q in quotes.items():
                    self._last[sym] = q.ltp
                for order in list(self._orders.values()):
                    if order.status in (BrokerOrderStatus.OPEN, BrokerOrderStatus.TRIGGER_PENDING):
                        self._try_match(order)
                if self._snapshot() != previous:
                    await self._save()
            except BaseException:
                self._restore(previous)
                raise

    def _slip(self, side: BrokerOrderSide, px: Decimal) -> Decimal:
        s = self.config.slippage_points
        return px + s if side == BrokerOrderSide.BUY else max(Decimal("0.05"), px - s)

    def _try_match(self, order: _PaperOrder) -> None:
        req = order.request
        ltp = self._last.get(req.tradingsymbol)
        if ltp is None:
            return
        t = req.order_type
        if t in (BrokerOrderType.SL_LIMIT, BrokerOrderType.SL_MARKET) and not order.triggered:
            hit = ltp <= req.trigger_price if req.transaction_type == BrokerOrderSide.SELL else ltp >= req.trigger_price
            if not hit:
                return
            order.triggered = True
        if t in (BrokerOrderType.MARKET, BrokerOrderType.SL_MARKET):
            self._fill(order, self._slip(req.transaction_type, ltp))
            return
        # LIMIT / triggered SL-LIMIT: fills only if the market is at or better than the limit
        if req.transaction_type == BrokerOrderSide.BUY:
            if ltp <= req.price:
                self._fill(order, min(req.price, self._slip(req.transaction_type, ltp)))
        else:
            if ltp >= req.price:
                self._fill(order, max(req.price, self._slip(req.transaction_type, ltp)))

    def _fill(self, order: _PaperOrder, price: Decimal) -> None:
        req = order.request
        qty = req.quantity
        value = price * qty
        pos = self._positions.get(req.tradingsymbol)
        if req.transaction_type == BrokerOrderSide.SELL and (pos is None or pos.quantity < qty):
            # Another resting sell may have filled since this order was accepted.
            # Never invent cash or a short sale in the long-only paper account.
            order.status = BrokerOrderStatus.REJECTED
            return
        if req.transaction_type == BrokerOrderSide.BUY:
            self._cash -= value
            if pos:
                total = pos.quantity + qty
                pos.average_price = (pos.average_price * pos.quantity + value) / total
                pos.quantity = total
            else:
                self._positions[req.tradingsymbol] = BrokerPosition(
                    tradingsymbol=req.tradingsymbol, exchange=req.exchange, instrument_token=0,
                    quantity=qty, average_price=price, last_price=price, pnl=Decimal("0"))
        else:
            self._cash += value
            if pos:
                pos.quantity -= qty
                if pos.quantity <= 0:
                    del self._positions[req.tradingsymbol]
        order.status, order.filled_qty, order.average_price = BrokerOrderStatus.COMPLETE, qty, price

    # ---- order API --------------------------------------------------------------------------
    @_durable_operation(mutates=True)
    async def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
        if self.config.fill_delay_ms > 0:
            await asyncio.sleep(self.config.fill_delay_ms / 1000.0)
        if request.quantity <= 0:
            return BrokerOrderResponse("", BrokerOrderStatus.REJECTED, "quantity must be > 0")
        if request.order_type in (BrokerOrderType.LIMIT, BrokerOrderType.SL_LIMIT) and not request.price:
            return BrokerOrderResponse("", BrokerOrderStatus.REJECTED, "limit price required")
        if request.order_type in (BrokerOrderType.SL_LIMIT, BrokerOrderType.SL_MARKET) and not request.trigger_price:
            return BrokerOrderResponse("", BrokerOrderStatus.REJECTED, "trigger price required")
        if request.transaction_type == BrokerOrderSide.SELL:
            held = self._positions.get(request.tradingsymbol)
            if held is None or held.quantity < request.quantity:
                return BrokerOrderResponse("", BrokerOrderStatus.REJECTED, "no position to sell (paper broker is long-only)")
        if request.order_type == BrokerOrderType.MARKET and request.tradingsymbol not in self._last:
            return BrokerOrderResponse("", BrokerOrderStatus.REJECTED, f"no live price for {request.tradingsymbol}")

        oid = f"PAPER_{uuid.uuid4().hex[:10].upper()}"
        initial = (BrokerOrderStatus.TRIGGER_PENDING
                   if request.order_type in (BrokerOrderType.SL_LIMIT, BrokerOrderType.SL_MARKET)
                   else BrokerOrderStatus.OPEN)
        order = _PaperOrder(request=request, status=initial)
        self._orders[oid] = order
        self._try_match(order)
        status = BrokerOrderStatus.COMPLETE if order.status == BrokerOrderStatus.COMPLETE else BrokerOrderStatus.OPEN
        return BrokerOrderResponse(oid, status, "Paper order accepted")

    @_durable_operation(mutates=True)
    async def modify_order(self, order_id: str, price: Optional[Decimal] = None,
                           trigger_price: Optional[Decimal] = None, quantity: Optional[int] = None) -> bool:
        order = self._orders.get(order_id)
        if order is None or order.status not in (BrokerOrderStatus.OPEN, BrokerOrderStatus.TRIGGER_PENDING):
            return False
        if price is not None:
            order.request.price = price
        if trigger_price is not None:
            order.request.trigger_price = trigger_price
        if quantity is not None:
            order.request.quantity = quantity
        self._try_match(order)
        return True

    @_durable_operation(mutates=True)
    async def cancel_order(self, order_id: str) -> bool:
        order = self._orders.get(order_id)
        if order is None or order.status not in (BrokerOrderStatus.OPEN, BrokerOrderStatus.TRIGGER_PENDING):
            return False
        order.status = BrokerOrderStatus.CANCELLED
        return True

    @_durable_operation()
    async def get_order_status(self, order_id: str) -> OrderStatusInfo:
        o = self._orders.get(order_id)
        if o is None:
            return OrderStatusInfo(order_id, BrokerOrderStatus.UNKNOWN, message="paper order not found")
        return OrderStatusInfo(order_id, o.status, o.filled_qty, o.average_price)

    @_durable_operation()
    async def get_order_book(self) -> List[BrokerOrderSnapshot]:
        out = []
        for oid, order in self._orders.items():
            req = order.request
            out.append(BrokerOrderSnapshot(oid, req.tradingsymbol, req.exchange, req.transaction_type,
                req.quantity, order.status, order.filled_qty, order.average_price, req.trigger_price, req.tag))
        return out

    @_durable_operation()
    async def get_positions(self) -> List[BrokerPosition]:
        out = []
        for p in self._positions.values():
            last = self._last.get(p.tradingsymbol, p.average_price)
            p.last_price = last
            p.pnl = (last - p.average_price) * p.quantity
            out.append(p)
        return out

    async def get_order_history(self) -> List[BrokerOrderSnapshot]:
        return await self.get_order_book()

    @_durable_operation()
    async def get_trade_history(self) -> List[BrokerTradeRecord]:
        out: List[BrokerTradeRecord] = []
        for oid, order in self._orders.items():
            if order.filled_qty <= 0 or order.average_price is None:
                continue
            req = order.request
            tid = f"{oid}:FILL:{order.filled_qty}"
            out.append(BrokerTradeRecord(
                broker_name="PAPER", account_key="PAPER_LOCAL", broker_trade_id=tid,
                broker_order_id=oid, exchange=req.exchange, trading_symbol=req.tradingsymbol,
                transaction_side=req.transaction_type, filled_quantity=order.filled_qty,
                fill_price=order.average_price, fill_timestamp=datetime.now(timezone.utc),
                product_type="MIS", raw_response={"paper": True, "order_id": oid},
            ))
        return out
