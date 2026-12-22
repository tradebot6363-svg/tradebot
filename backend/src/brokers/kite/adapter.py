"""
src/brokers/kite/adapter.py
Zerodha Kite Connect v3 REST adapter conforming to IBrokerAdapter.
"""
import asyncio
from typing import List, Dict, Optional, Iterable
from decimal import Decimal
import logging
from datetime import datetime
from kiteconnect import KiteConnect
from src.brokers.base import IBrokerAdapter
from src.brokers.models import (
    quote_timestamp,
    BrokerOrderRequest, BrokerOrderResponse,
    BrokerOrderStatus, BrokerOrderSide, BrokerOrderType,
    BrokerPosition, InstrumentInfo, Quote, OrderStatusInfo, BrokerOrderSnapshot,
    BrokerTradeRecord
)
from src.brokers.kite.auth import KiteAuthenticator

logger = logging.getLogger("TradeBot.KiteAdapter")

class KiteBrokerAdapter(IBrokerAdapter):
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        user_id: str,
        password: str,
        totp_key: str,
        access_token: str = ""
    ):
        self.api_key = api_key
        self.api_secret = api_secret
        self.user_id = user_id
        self.kite = KiteConnect(api_key=api_key)
        self.auth = KiteAuthenticator(api_key, api_secret, user_id, password, totp_key, access_token)
        self.access_token: Optional[str] = None
        self._instruments_cache: List[InstrumentInfo] = []
        self._instruments_exchange: Optional[str] = None

    async def authenticate(self) -> bool:
        token = await self.auth.get_access_token_headless()
        if token:
            self.access_token = token
            self.kite.set_access_token(token)
            logger.info("Successfully authenticated Kite Connect session.")
            return True
        logger.error("Kite authentication failed.")
        return False

    async def get_instruments(self, exchange: str = "NFO") -> List[InstrumentInfo]:
        exchange = str(exchange or "NFO").upper()
        if self._instruments_cache and self._instruments_exchange == exchange:
            return self._instruments_cache

        try:
            raw_instruments = await asyncio.to_thread(self.kite.instruments, exchange)
            parsed = []
            for item in raw_instruments:
                parsed.append(InstrumentInfo(
                    instrument_token=item["instrument_token"],
                    exchange_token=item["exchange_token"],
                    tradingsymbol=item["tradingsymbol"],
                    name=item["name"],
                    last_price=Decimal(str(item.get("last_price", 0.0))),
                    expiry=item.get("expiry"),
                    strike=Decimal(str(item.get("strike", 0.0))) if item.get("strike") else None,
                    tick_size=Decimal(str(item.get("tick_size", 0.05))),
                    lot_size=item.get("lot_size", 1),
                    instrument_type=item.get("instrument_type", ""),
                    segment=item.get("segment", ""),
                    exchange=item.get("exchange", exchange)
                ))
            self._instruments_cache = parsed
            self._instruments_exchange = exchange
            return self._instruments_cache
        except Exception as e:
            logger.warning(f"Could not load live instruments from Kite ({e}); using cached/fallback.")
            return []

    async def get_available_margin(self) -> Decimal:
        try:
            margins = await asyncio.to_thread(self.kite.margins, "equity")
            net = margins.get("net", 0.0)
            return Decimal(str(net))
        except Exception as e:
            logger.error(f"Error fetching margins from Kite: {e}")
            return Decimal("0.0")

    async def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
        order_type_map = {
            BrokerOrderType.MARKET: self.kite.ORDER_TYPE_MARKET,
            BrokerOrderType.LIMIT: self.kite.ORDER_TYPE_LIMIT,
            BrokerOrderType.SL_LIMIT: self.kite.ORDER_TYPE_SL,
            BrokerOrderType.SL_MARKET: self.kite.ORDER_TYPE_SLM,
        }
        side_map = {
            BrokerOrderSide.BUY: self.kite.TRANSACTION_TYPE_BUY,
            BrokerOrderSide.SELL: self.kite.TRANSACTION_TYPE_SELL,
        }

        try:
            order_id = await asyncio.to_thread(
                self.kite.place_order,
                variety=self.kite.VARIETY_REGULAR,
                exchange=request.exchange,
                tradingsymbol=request.tradingsymbol,
                transaction_type=side_map[request.transaction_type],
                quantity=request.quantity,
                product=self.kite.PRODUCT_MIS,
                order_type=order_type_map[request.order_type],
                price=float(request.price) if request.price else None,
                trigger_price=float(request.trigger_price) if request.trigger_price else None,
                tag=request.tag or "tradebot"
            )
            if not isinstance(order_id, (str, int)) or isinstance(order_id, bool) or not str(order_id).strip():
                return BrokerOrderResponse("", BrokerOrderStatus.UNKNOWN, "Kite returned an unrecognized or empty order ID")
            return BrokerOrderResponse(
                order_id=str(order_id).strip(),
                status=BrokerOrderStatus.OPEN,
                message="Submitted to Kite"
            )
        except Exception as e:
            logger.error("Kite order placement outcome unknown: %s", type(e).__name__)
            return BrokerOrderResponse(
                order_id="",
                status=BrokerOrderStatus.UNKNOWN,
                message=f"Order placement outcome unknown ({type(e).__name__})"
            )

    async def modify_order(
        self,
        order_id: str,
        price: Optional[Decimal] = None,
        trigger_price: Optional[Decimal] = None,
        quantity: Optional[int] = None
    ) -> bool:
        try:
            await asyncio.to_thread(
                self.kite.modify_order,
                variety=self.kite.VARIETY_REGULAR,
                order_id=order_id,
                price=float(price) if price else None,
                trigger_price=float(trigger_price) if trigger_price else None,
                quantity=quantity
            )
            return True
        except Exception as e:
            logger.error(f"Failed to modify order {order_id} on Kite: {e}")
            return False

    async def cancel_order(self, order_id: str) -> bool:
        try:
            await asyncio.to_thread(
                self.kite.cancel_order,
                variety=self.kite.VARIETY_REGULAR,
                order_id=order_id
            )
            return True
        except Exception as e:
            logger.error(f"Failed to cancel order {order_id} on Kite: {e}")
            return False

    async def get_positions(self) -> List[BrokerPosition]:
        try:
            res = await asyncio.to_thread(self.kite.positions)
            day_positions = res.get("day", [])
            output = []
            for pos in day_positions:
                output.append(BrokerPosition(
                    tradingsymbol=pos["tradingsymbol"],
                    exchange=pos["exchange"],
                    instrument_token=pos["instrument_token"],
                    quantity=pos["quantity"],
                    average_price=Decimal(str(pos.get("average_price", 0.0))),
                    last_price=Decimal(str(pos.get("last_price", 0.0))),
                    pnl=Decimal(str(pos.get("pnl", 0.0)))
                ))
            return output
        except Exception as e:
            logger.error(f"Failed to fetch positions from Kite: {e}")
            raise RuntimeError("Kite positions unavailable; fail-closed reconciliation required") from e


    def get_spot_instrument(self, underlying: str) -> Optional[InstrumentInfo]:
        from src.data.index_spot import spot_instrument
        return spot_instrument(underlying, "kite")

    async def get_quotes(self, instruments: Iterable[InstrumentInfo]) -> Dict[str, Quote]:
        keys = {f"{i.exchange}:{i.tradingsymbol}": i.tradingsymbol for i in instruments}
        if not keys:
            return {}
        try:
            raw = await asyncio.to_thread(self.kite.quote, list(keys))
        except Exception as e:
            logger.error(f"Kite quote failed: {e}")
            return {}
        out: Dict[str, Quote] = {}
        for key, row in raw.items():
            symbol = keys.get(key)
            if symbol is None or row.get("last_price") is None:
                continue
            ltp_val = Decimal(str(row["last_price"]))
            if ltp_val <= 0:
                continue
            ohlc = row.get("ohlc") or {}
            depth = row.get("depth") or {}
            bids, asks = depth.get("buy") or [], depth.get("sell") or []
            open_px = Decimal(str(ohlc.get("open") or 0))
            out[symbol] = Quote(
                symbol=symbol,
                ltp=ltp_val,
                open=open_px if open_px > 0 else None,
                observed_at=quote_timestamp(row.get("timestamp")),
                bid=Decimal(str(bids[0]["price"])) if bids and bids[0].get("price") else None,
                ask=Decimal(str(asks[0]["price"])) if asks and asks[0].get("price") else None,
                depth_qty=min(int(bids[0].get("quantity", 0)), int(asks[0].get("quantity", 0))) if bids and asks else None,
            )
        return out

    async def get_order_book(self) -> List[BrokerOrderSnapshot]:
        try:
            rows = await asyncio.to_thread(self.kite.orders)
            out = []
            for row in rows or []:
                raw = str(row.get("status", "")).upper()
                status = {"COMPLETE": BrokerOrderStatus.COMPLETE, "REJECTED": BrokerOrderStatus.REJECTED,
                    "CANCELLED": BrokerOrderStatus.CANCELLED, "TRIGGER PENDING": BrokerOrderStatus.TRIGGER_PENDING,
                    "PARTIAL": BrokerOrderStatus.PARTIALLY_FILLED, "PARTIALLY FILLED": BrokerOrderStatus.PARTIALLY_FILLED,
                    "OPEN": BrokerOrderStatus.OPEN, "OPEN PENDING": BrokerOrderStatus.OPEN,
                    "VALIDATION PENDING": BrokerOrderStatus.OPEN, "PUT ORDER REQ RECEIVED": BrokerOrderStatus.OPEN,
                    "MODIFY PENDING": BrokerOrderStatus.OPEN, "CANCEL PENDING": BrokerOrderStatus.OPEN,
                    "AMO REQ RECEIVED": BrokerOrderStatus.OPEN}.get(raw, BrokerOrderStatus.UNKNOWN)
                side = BrokerOrderSide.BUY if str(row.get("transaction_type", "BUY")).upper() == "BUY" else BrokerOrderSide.SELL
                avg = row.get("average_price")
                trigger = row.get("trigger_price")
                out.append(BrokerOrderSnapshot(str(row.get("order_id", "")), str(row.get("tradingsymbol", "")),
                    str(row.get("exchange", "NFO")), side, int(row.get("quantity") or 0), status,
                    int(row.get("filled_quantity") or 0), Decimal(str(avg)) if avg else None,
                    Decimal(str(trigger)) if trigger else None, row.get("tag"), row.get("instrument_token")))
            return out
        except Exception as exc:
            raise RuntimeError("Kite order book unavailable; fail-closed reconciliation required") from exc

    async def get_order_status(self, order_id: str) -> OrderStatusInfo:
        try:
            history = await asyncio.to_thread(self.kite.order_history, order_id)
        except Exception as e:
            logger.error(f"Kite order_history failed: {e}")
            return OrderStatusInfo(order_id, BrokerOrderStatus.UNKNOWN, message=f"status unavailable: {e}")
        if not history:
            return OrderStatusInfo(order_id, BrokerOrderStatus.UNKNOWN, message="no history yet; order state unconfirmed")
        last = history[-1]
        raw = str(last.get("status", "")).upper()
        status = {
            "COMPLETE": BrokerOrderStatus.COMPLETE,
            "REJECTED": BrokerOrderStatus.REJECTED,
            "CANCELLED": BrokerOrderStatus.CANCELLED,
            "TRIGGER PENDING": BrokerOrderStatus.TRIGGER_PENDING,
            "PARTIAL": BrokerOrderStatus.PARTIALLY_FILLED,
            "PARTIALLY FILLED": BrokerOrderStatus.PARTIALLY_FILLED,
            "OPEN": BrokerOrderStatus.OPEN,
            "OPEN PENDING": BrokerOrderStatus.OPEN,
            "VALIDATION PENDING": BrokerOrderStatus.OPEN,
            "PUT ORDER REQ RECEIVED": BrokerOrderStatus.OPEN,
            "MODIFY PENDING": BrokerOrderStatus.OPEN,
            "CANCEL PENDING": BrokerOrderStatus.OPEN,
            "AMO REQ RECEIVED": BrokerOrderStatus.OPEN,
        }.get(raw, BrokerOrderStatus.UNKNOWN)
        avg = last.get("average_price")
        return OrderStatusInfo(
            order_id=order_id, status=status, filled_qty=int(last.get("filled_quantity") or 0),
            average_price=Decimal(str(avg)) if avg else None, message=last.get("status_message"),
        )

    async def get_order_history(self) -> List[BrokerOrderSnapshot]:
        return await self.get_order_book()

    async def get_trade_history(self) -> List[BrokerTradeRecord]:
        try:
            rows = await asyncio.to_thread(self.kite.trades)
        except Exception as exc:
            raise RuntimeError("Kite trade book unavailable; fail-closed reconciliation required") from exc
        out: List[BrokerTradeRecord] = []
        for row in rows or []:
            trade_id = str(row.get("trade_id") or "")
            order_id = str(row.get("order_id") or "")
            if not trade_id:
                trade_id = "fallback:" + ":".join([
                    order_id, str(row.get("tradingsymbol", "")),
                    str(row.get("exchange_timestamp") or row.get("order_timestamp") or ""),
                    str(row.get("quantity") or ""),
                    str(row.get("average_price") or row.get("price") or ""),
                ])
            timestamp_raw = row.get("exchange_timestamp") or row.get("order_timestamp")
            try:
                fill_time = datetime.fromisoformat(str(timestamp_raw).replace("Z", "+00:00")) if timestamp_raw else datetime.now()
            except ValueError:
                fill_time = datetime.now()
            side = BrokerOrderSide.BUY if str(row.get("transaction_type", "BUY")).upper() == "BUY" else BrokerOrderSide.SELL
            redacted = {k: v for k, v in row.items() if k.lower() not in {
                "api_key", "access_token", "password", "totp", "secret", "authorization"
            }}
            out.append(BrokerTradeRecord(
                broker_name="KITE", account_key=str(self.user_id or "UNKNOWN"),
                broker_trade_id=trade_id, broker_order_id=order_id,
                exchange=str(row.get("exchange", "NFO")), trading_symbol=str(row.get("tradingsymbol", "")),
                transaction_side=side, filled_quantity=int(row.get("quantity") or 0),
                fill_price=Decimal(str(row.get("average_price") or row.get("price") or "0")),
                fill_timestamp=fill_time, product_type=str(row.get("product") or "MIS"),
                raw_response=redacted, identity_is_fallback=not bool(row.get("trade_id")),
            ))
        return out
