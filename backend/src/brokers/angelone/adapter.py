"""
src/brokers/angelone/adapter.py
Angel One SmartAPI broker adapter conforming to IBrokerAdapter.

Angel One SmartAPI specifics:
  - Uses 'symboltoken' (string) instead of numeric instrument_token
  - Exchange values: 'NSE', 'NFO', 'BSE', 'MCX'
  - Product types: INTRADAY, DELIVERY, CARRYFORWARD, MARGIN, BO, AMO
  - Order types: MARKET, LIMIT, STOPLOSS_LIMIT, STOPLOSS_MARKET
  - Variety: NORMAL, STOPLOSS, AMO, ROBO
  - Duration: DAY, IOC
  - Instrument list is fetched via a separate OpenAPI JSON endpoint
"""
import asyncio
import json
import logging
from datetime import datetime, date
from decimal import Decimal
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import httpx

from src.brokers.base import IBrokerAdapter
from src.brokers.models import (
    quote_timestamp,
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerOrderSide,
    BrokerOrderStatus,
    BrokerOrderType,
    BrokerTradeRecord,
    BrokerPosition,
    InstrumentInfo,
    OrderStatusInfo,
    Quote,
    BrokerOrderSnapshot,
)
from src.brokers.angelone.auth import AngelOneAuthenticator

logger = logging.getLogger("TradeBot.AngelOneAdapter")

# Angel One publishes the full instrument master as a JSON file
ANGEL_INSTRUMENT_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


class AngelOneBrokerAdapter(IBrokerAdapter):
    """
    Full-featured Angel One SmartAPI adapter.
    Maps canonical BrokerOrderRequest/Response to Angel One's REST semantics.
    """

    # ---- Angel One enum mappings ----
    ORDER_TYPE_MAP: Dict[BrokerOrderType, str] = {
        BrokerOrderType.MARKET: "MARKET",
        BrokerOrderType.LIMIT: "LIMIT",
        BrokerOrderType.SL_LIMIT: "STOPLOSS_LIMIT",
        BrokerOrderType.SL_MARKET: "STOPLOSS_MARKET",
    }

    SIDE_MAP: Dict[BrokerOrderSide, str] = {
        BrokerOrderSide.BUY: "BUY",
        BrokerOrderSide.SELL: "SELL",
    }

    VARIETY_MAP: Dict[BrokerOrderType, str] = {
        BrokerOrderType.MARKET: "NORMAL",
        BrokerOrderType.LIMIT: "NORMAL",
        BrokerOrderType.SL_LIMIT: "STOPLOSS",
        BrokerOrderType.SL_MARKET: "STOPLOSS",
    }

    def __init__(
        self,
        api_key: str,
        client_id: str,
        password: str,
        totp_secret: str,
    ):
        self.api_key = api_key
        self.client_id = client_id
        self.password = password
        self.totp_secret = totp_secret

        self.auth = AngelOneAuthenticator(api_key, client_id, password, totp_secret)
        self._smart_api = None  # Lazy-initialised SmartConnect instance
        self._jwt_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._instruments_cache: List[InstrumentInfo] = []
        self._instruments_loaded_on: Optional[date] = None
        self._instruments_exchange: Optional[str] = None
        self._symbol_token_map: Dict[str, str] = {}  # tradingsymbol -> symboltoken
        self._order_params: Dict[str, Dict] = {}     # order_id -> params used at placement (needed to modify)
        self._market_stream = None
        self._stream_max_age_seconds = 3.0

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------
    async def authenticate(self) -> bool:
        """Creates an Angel One session using SmartConnect + TOTP."""
        try:
            self.auth.validate_credentials()
            from SmartApi import SmartConnect

            self._smart_api = SmartConnect(api_key=self.api_key)
            jwt, refresh = await asyncio.to_thread(self.auth.create_session, self._smart_api)

            if jwt and refresh:
                self._jwt_token = jwt
                self._refresh_token = refresh
                self._feed_token = await asyncio.to_thread(self._smart_api.getfeedToken)
                if not self._feed_token:
                    logger.error("Angel One login returned tokens but no feed token.")
                    self._jwt_token = None
                    self._refresh_token = None
                    return False
                from src.brokers.angelone.market_stream import AngelOneMarketStream
                if self._market_stream is not None:
                    self._market_stream.close()
                self._market_stream = AngelOneMarketStream(
                    self._jwt_token, self.api_key, self.client_id, self._feed_token
                )
                logger.info("Angel One authenticated; JWT and feed token received.")
                return True

            logger.error("Angel One authentication returned empty tokens.")
            return False

        except ImportError:
            logger.error(
                "smartapi-python package not installed. "
                "Run: pip install smartapi-python"
            )
            return False
        except Exception as e:
            logger.error(f"Angel One authentication failed: {e}", exc_info=True)
            return False

    # ------------------------------------------------------------------
    # Instruments
    # ------------------------------------------------------------------
    async def get_instruments(self, exchange: str = "NFO") -> List[InstrumentInfo]:
        """
        Downloads the Angel One OpenAPI instrument master JSON and caches it.
        Falls back to a local cached copy if the download fails.
        """
        # The master changes daily (new expiries / strikes) and differs per exchange.
        exchange = str(exchange or "NFO").upper()
        if (
            self._instruments_cache
            and self._instruments_loaded_on == date.today()
            and self._instruments_exchange == exchange
        ):
            return self._instruments_cache
        self._instruments_cache = []
        self._instruments_exchange = None

        from config.settings import BASE_DIR
        cache_path = BASE_DIR / "data" / "angel_instruments_cache.json"
        raw_data: list = []

        # Try downloading fresh
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(ANGEL_INSTRUMENT_URL)
                resp.raise_for_status()
                raw_data = resp.json()
                # Persist to local cache
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(raw_data), encoding="utf-8")
                logger.info(f"Downloaded {len(raw_data)} instruments from Angel One.")
        except Exception as e:
            logger.warning(f"Failed to download Angel One instruments ({e}); trying local cache.")
            if cache_path.exists():
                raw_data = json.loads(cache_path.read_text(encoding="utf-8"))
                logger.info(f"Loaded {len(raw_data)} instruments from local cache.")
            else:
                logger.error("No Angel One instrument cache available.")
                return []

        # Parse and filter by exchange
        parsed: List[InstrumentInfo] = []
        for item in raw_data:
            item_exchange = item.get("exch_seg", "")
            if item_exchange != exchange:
                continue

            symbol = item.get("symbol", "")
            name = item.get("name", "")
            token = item.get("token", "")
            strike_val = item.get("strike", "0")
            expiry_raw = item.get("expiry", "")
            lot_size = int(item.get("lotsize", "1") or "1")
            tick_size_val = item.get("tick_size", "0.05")
            inst_type = item.get("instrumenttype", "")

            # Parse expiry (Angel One format: '26NOV2026' or 'ddMMMYYYY')
            expiry_dt = None
            if expiry_raw:
                for fmt in ("%d%b%Y", "%Y-%m-%d"):
                    try:
                        expiry_dt = datetime.strptime(expiry_raw.upper(), fmt)
                        break
                    except ValueError:
                        continue

            # Map Angel One instrument types to our canonical types
            canon_type = inst_type  # OPTIDX -> option index
            if inst_type in ("OPTIDX", "OPTSTK"):
                # Determine CE or PE from the symbol suffix
                if symbol.upper().endswith("CE"):
                    canon_type = "CE"
                elif symbol.upper().endswith("PE"):
                    canon_type = "PE"
            elif inst_type == "FUTIDX":
                canon_type = "FUT"

            info = InstrumentInfo(
                instrument_token=int(token) if token else 0,
                exchange_token=int(token) if token else 0,
                tradingsymbol=symbol,
                name=name,
                last_price=Decimal("0.0"),
                expiry=expiry_dt,
                strike=Decimal(str(strike_val)) / Decimal("100") if strike_val else None,
                tick_size=Decimal(str(tick_size_val)),
                lot_size=lot_size,
                instrument_type=canon_type,
                segment=item_exchange,
                exchange=item_exchange,
            )
            parsed.append(info)
            self._symbol_token_map[symbol] = str(token)

        self._instruments_cache = parsed
        self._instruments_loaded_on = date.today()
        self._instruments_exchange = exchange
        logger.info(f"Parsed {len(parsed)} {exchange} instruments from Angel One master.")
        return self._instruments_cache

    def get_spot_instrument(self, underlying: str) -> Optional[InstrumentInfo]:
        from src.data.index_spot import spot_instrument
        return spot_instrument(underlying, "angel")

    def get_symbol_token(self, tradingsymbol: str) -> Optional[str]:
        """Looks up the Angel One symboltoken for a given tradingsymbol."""
        return self._symbol_token_map.get(tradingsymbol)

    # ------------------------------------------------------------------
    # Margin
    # ------------------------------------------------------------------
    async def get_available_margin(self) -> Decimal:
        """Retrieves available funds / margin from Angel One."""
        if not self._smart_api:
            return Decimal("0.0")
        try:
            rms_data = await asyncio.to_thread(self._smart_api.rmsLimit)
            if rms_data and rms_data.get("status"):
                net = rms_data["data"].get("net", "0")
                available = rms_data["data"].get("availablecash", net)
                return Decimal(str(available))
            return Decimal("0.0")
        except Exception as e:
            logger.error(f"Error fetching margin from Angel One: {e}")
            return Decimal("0.0")

    # ------------------------------------------------------------------
    # Order placement
    # ------------------------------------------------------------------
    async def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
        """Places an order on Angel One SmartAPI."""
        if not self._smart_api:
            return BrokerOrderResponse(
                order_id="",
                status=BrokerOrderStatus.REJECTED,
                message="Angel One session not initialised. Call authenticate() first.",
            )

        symbol_token = self.get_symbol_token(request.tradingsymbol)
        if not symbol_token:
            return BrokerOrderResponse(
                order_id="",
                status=BrokerOrderStatus.REJECTED,
                message=f"Symbol token not found for {request.tradingsymbol}. Load instruments first.",
            )

        order_params = {
            "variety": self.VARIETY_MAP.get(request.order_type, "NORMAL"),
            "tradingsymbol": request.tradingsymbol,
            "symboltoken": symbol_token,
            "transactiontype": self.SIDE_MAP[request.transaction_type],
            "exchange": request.exchange,
            "ordertype": self.ORDER_TYPE_MAP[request.order_type],
            "producttype": "INTRADAY",  # MIS equivalent for options day-trading
            "duration": "DAY",
            "quantity": str(request.quantity),
        }

        if request.price is not None:
            order_params["price"] = str(float(request.price))
        else:
            order_params["price"] = "0"

        if request.trigger_price is not None:
            order_params["triggerprice"] = str(float(request.trigger_price))
        else:
            order_params["triggerprice"] = "0"

        if request.tag:
            order_params["ordertag"] = request.tag[:20]  # Angel One limit: 20 chars

        try:
            response = await asyncio.to_thread(self._smart_api.placeOrder, order_params)
            if isinstance(response, (str, int)) and not isinstance(response, bool) and str(response).strip():
                order_id = str(response).strip()
                self._order_params[order_id] = dict(order_params)
                logger.info(
                    f"Angel One order placed: {order_id} | "
                    f"{request.transaction_type.value} {request.quantity} "
                    f"{request.tradingsymbol} @ {request.order_type.value}"
                )
                return BrokerOrderResponse(
                    order_id=order_id,
                    status=BrokerOrderStatus.OPEN,
                    message="Submitted to Angel One",
                )
            else:
                return BrokerOrderResponse(
                    order_id="",
                    status=BrokerOrderStatus.UNKNOWN,
                    message="Angel One returned an unrecognized or empty order ID",
                )
        except Exception as e:
            logger.error("Angel One order placement outcome unknown: %s", type(e).__name__)
            return BrokerOrderResponse(
                order_id="",
                status=BrokerOrderStatus.UNKNOWN,
                message=f"Order placement outcome unknown ({type(e).__name__})",
            )

    # ------------------------------------------------------------------
    # Order modification (for dynamic trailing SL)
    # ------------------------------------------------------------------
    async def modify_order(
        self,
        order_id: str,
        price: Optional[Decimal] = None,
        trigger_price: Optional[Decimal] = None,
        quantity: Optional[int] = None,
    ) -> bool:
        """Modifies an existing order on Angel One (e.g. trailing stop-loss ratchet)."""
        if not self._smart_api:
            logger.error("Cannot modify order: Angel One session not initialised.")
            return False

        base = self._order_params.get(order_id)
        if base is None:
            # After a restart, _order_params is empty. Reconstruct from the broker order book.
            logger.warning(f"Order {order_id} not in local cache; fetching from broker order book.")
            try:
                book = await asyncio.to_thread(self._smart_api.orderBook)
                for row in (book or {}).get("data") or []:
                    if str(row.get("orderid")) == str(order_id):
                        base = {
                            "variety": str(row.get("variety", "NORMAL")).upper(),
                            "orderid": str(order_id),
                            "ordertype": str(row.get("ordertype", "STOPLOSS_LIMIT")).upper(),
                            "producttype": str(row.get("producttype", "INTRADAY")).upper(),
                            "duration": str(row.get("duration", "DAY")).upper(),
                            "price": str(row.get("price", "0")),
                            "triggerprice": str(row.get("triggerprice", "0")),
                            "quantity": str(row.get("quantity", "0")),
                            "tradingsymbol": str(row.get("tradingsymbol", "")),
                            "symboltoken": str(row.get("symboltoken", "")),
                            "exchange": str(row.get("exchange", "NFO")),
                        }
                        self._order_params[order_id] = base
                        logger.info(f"Reconstructed order params for {order_id} from broker order book.")
                        break
            except Exception as e:
                logger.error(f"Failed to reconstruct order params for {order_id}: {e}")

        if base is None:
            logger.error(f"Cannot modify order {order_id}: original parameters unknown (not in order book either).")
            return False

        # Angel One's modifyOrder needs the FULL order definition, not just the changed fields.
        modify_params: Dict = {
            "variety": base["variety"],
            "orderid": order_id,
            "ordertype": base["ordertype"],
            "producttype": base["producttype"],
            "duration": base["duration"],
            "price": str(float(price)) if price is not None else base["price"],
            "triggerprice": str(float(trigger_price)) if trigger_price is not None else base.get("triggerprice", "0"),
            "quantity": str(quantity) if quantity is not None else base["quantity"],
            "tradingsymbol": base["tradingsymbol"],
            "symboltoken": base["symboltoken"],
            "exchange": base["exchange"],
        }

        try:
            result = await asyncio.to_thread(self._smart_api.modifyOrder, modify_params)
            ok = bool(result.get("status")) if isinstance(result, dict) else bool(result)
            if ok:
                base.update({k: modify_params[k] for k in ("price", "triggerprice", "quantity")})
                logger.info(
                    f"Angel One order {order_id} modified: "
                    f"trigger={trigger_price}, price={price}"
                )
                return True
            logger.warning(f"Angel One modify rejected/falsy for order {order_id}: {result!r}")
            return False
        except Exception as e:
            logger.error(f"Failed to modify Angel One order {order_id}: {e}")
            return False

    # ------------------------------------------------------------------
    # Order cancellation
    # ------------------------------------------------------------------
    async def cancel_order(self, order_id: str) -> bool:
        """Cancels an open or trigger-pending order on Angel One."""
        if not self._smart_api:
            return False
        try:
            known = self._order_params.get(order_id, {}).get("variety")
            varieties = [known] if known else ["NORMAL", "STOPLOSS"]
            for variety in varieties:
                try:
                    result = await asyncio.to_thread(self._smart_api.cancelOrder, order_id, variety)
                    ok = bool(result.get("status")) if isinstance(result, dict) else bool(result)
                    if ok:
                        logger.info(f"Angel One order {order_id} cancelled (variety={variety}).")
                        return True
                except Exception:
                    continue
            logger.warning(f"Could not cancel Angel One order {order_id} under any variety.")
            return False
        except Exception as e:
            logger.error(f"Failed to cancel Angel One order {order_id}: {e}")
            return False

    # ------------------------------------------------------------------
    # Positions
    # ------------------------------------------------------------------
    async def get_positions(self) -> List[BrokerPosition]:
        """Fetches current day positions from Angel One."""
        if not self._smart_api:
            raise RuntimeError("Angel One session unavailable; positions cannot be confirmed")
        try:
            position_data = await asyncio.to_thread(self._smart_api.position)
            if not position_data or not position_data.get("status"):
                raise RuntimeError(f"Angel One position API did not confirm success: {position_data!r}")

            positions_list = position_data.get("data", []) or []
            output: List[BrokerPosition] = []

            for pos in positions_list:
                net_qty = int(pos.get("netqty", 0))
                if net_qty == 0:
                    continue

                output.append(
                    BrokerPosition(
                        tradingsymbol=pos.get("tradingsymbol", ""),
                        exchange=pos.get("exchange", "NFO"),
                        instrument_token=int(pos.get("symboltoken", 0)),
                        quantity=net_qty,
                        average_price=Decimal(str(pos.get("averageprice", 0))),
                        last_price=Decimal(str(pos.get("ltp", 0))),
                        pnl=Decimal(str(pos.get("pnl", 0))),
                    )
                )
            return output
        except Exception as e:
            logger.error(f"Failed to fetch positions from Angel One: {e}")
            raise RuntimeError("Broker positions unavailable; fail-closed reconciliation required") from e

    # ------------------------------------------------------------------
    # Market data
    # ------------------------------------------------------------------
    async def get_quotes(self, instruments: Iterable[InstrumentInfo]) -> Dict[str, Quote]:
        """
        Return fresh SmartAPI WebSocket V2 QUOTE snapshots only.
        No silent REST fallback: missing/stale ticks are omitted so the engine's
        feed watchdog can block new entries rather than trade on delayed snapshots.
        """
        if not self._smart_api or not self._market_stream:
            return {}
        insts = list(instruments)
        if not insts:
            return {}
        try:
            if not self._market_stream.status()["started"]:
                self._market_stream.start()
            by_key = {}
            for inst in insts:
                exchange_type = self._market_stream.exchange_type(inst.exchange)
                token = str(inst.instrument_token)
                by_key[(exchange_type, token)] = inst
                self._market_stream.subscribe(inst.exchange, [token])
            # Give initial TLS handshake/subscription a bounded time; later calls do not block.
            if not self._market_stream.status()["connected"]:
                await asyncio.to_thread(self._market_stream._started.wait, 5.0)
            out: Dict[str, Quote] = {}
            for (exchange_type, token), inst in by_key.items():
                tick = self._market_stream.snapshot(inst.exchange, token, self._stream_max_age_seconds)
                if tick is None:
                    continue
                depth_qty = min(tick.bid_qty or 0, tick.ask_qty or 0) if tick.bid_qty is not None and tick.ask_qty is not None else None
                out[inst.tradingsymbol] = Quote(
                    symbol=inst.tradingsymbol, ltp=tick.ltp, open=tick.open_price,
                    bid=tick.bid, ask=tick.ask, depth_qty=depth_qty,
                    observed_at=quote_timestamp(getattr(tick, "exchange_timestamp_ms", None)),
                )
            return out
        except Exception as e:
            logger.error("Angel One WebSocket quote read failed: %s", e, exc_info=True)
            return {}

    async def reconcile_market_data(self, instruments: Iterable[InstrumentInfo]) -> None:
        """Reconcile WebSocket subscriptions to the engine's current desired set."""
        if not self._market_stream:
            return
        desired = [(i.exchange, str(i.instrument_token)) for i in instruments]
        self._market_stream.reconcile(desired)

    def market_stream_status(self) -> dict:
        return self._market_stream.status() if self._market_stream else {
            "started": False, "connected": False, "subscribed_instruments": 0,
            "cached_ticks": 0, "last_message_age_seconds": None,
            "last_error": "Not authenticated",
        }

    async def get_order_book(self) -> List[BrokerOrderSnapshot]:
        if not self._smart_api:
            raise RuntimeError("Angel One session unavailable; order book cannot be confirmed")
        try:
            response = await asyncio.to_thread(self._smart_api.orderBook)
            if not response or not response.get("status"):
                raise RuntimeError(f"Angel One order book did not confirm success: {response!r}")
            out = []
            for row in response.get("data") or []:
                raw = str(row.get("orderstatus") or row.get("status") or "").strip().lower()
                status = (BrokerOrderStatus.COMPLETE if raw == "complete" else
                          BrokerOrderStatus.PARTIALLY_FILLED if "partial" in raw else
                          BrokerOrderStatus.REJECTED if raw == "rejected" else
                          BrokerOrderStatus.CANCELLED if raw in ("cancelled", "canceled") else
                          BrokerOrderStatus.TRIGGER_PENDING if "trigger pending" in raw else
                          BrokerOrderStatus.OPEN if raw in (
                              "open", "pending", "open pending", "modify pending",
                              "cancel pending", "put order req received",
                              "validation pending", "after market order req received",
                          ) else
                          BrokerOrderStatus.UNKNOWN)
                side = BrokerOrderSide.BUY if str(row.get("transactiontype", "BUY")).upper() == "BUY" else BrokerOrderSide.SELL
                avg = row.get("averageprice")
                trigger = row.get("triggerprice")
                out.append(BrokerOrderSnapshot(str(row.get("orderid", "")), str(row.get("tradingsymbol", "")),
                    str(row.get("exchange", "NFO")), side, int(float(row.get("quantity") or 0)), status,
                    int(float(row.get("filledshares") or 0)), Decimal(str(avg)) if avg not in (None, "", "0", 0) else None,
                    Decimal(str(trigger)) if trigger not in (None, "", "0", 0) else None, row.get("ordertag"),
                    int(row.get("symboltoken") or 0) or None))
            return out
        except Exception as exc:
            raise RuntimeError("Angel One order book unavailable; fail-closed reconciliation required") from exc

    async def get_order_status(self, order_id: str) -> OrderStatusInfo:
        if not self._smart_api:
            return OrderStatusInfo(order_id, BrokerOrderStatus.REJECTED, message="session not initialised")
        try:
            book = await asyncio.to_thread(self._smart_api.orderBook)
        except Exception as e:
            logger.error(f"Angel One orderBook failed: {e}")
            return OrderStatusInfo(order_id, BrokerOrderStatus.UNKNOWN, message=f"status unavailable: {e}")
        for row in (book or {}).get("data") or []:
            if str(row.get("orderid")) != str(order_id):
                continue
            raw = str(row.get("orderstatus") or row.get("status") or "").strip().lower()
            if raw == "complete":
                status = BrokerOrderStatus.COMPLETE
            elif raw in ("partial", "partially filled", "partially executed"):
                status = BrokerOrderStatus.PARTIALLY_FILLED
            elif raw in ("rejected",):
                status = BrokerOrderStatus.REJECTED
            elif raw in ("cancelled", "canceled"):
                status = BrokerOrderStatus.CANCELLED
            elif "trigger pending" in raw or "after market order req received" in raw:
                status = BrokerOrderStatus.TRIGGER_PENDING
            elif raw in ("open", "pending", "open pending", "validation pending",
                         "put order req received", "modify pending", "cancel pending"):
                status = BrokerOrderStatus.OPEN
            else:
                status = BrokerOrderStatus.UNKNOWN
            avg = row.get("averageprice")
            return OrderStatusInfo(
                order_id=str(order_id),
                status=status,
                filled_qty=int(float(row.get("filledshares") or 0)),
                average_price=Decimal(str(avg)) if avg not in (None, "", 0, "0") else None,
                message=row.get("text") or None,
            )
        return OrderStatusInfo(order_id, BrokerOrderStatus.UNKNOWN, message="order not present in order book; acceptance/status unconfirmed")

    async def get_order_history(self) -> List[BrokerOrderSnapshot]:
        return await self.get_order_book()

    async def get_trade_history(self) -> List[BrokerTradeRecord]:
        if not self._smart_api:
            raise RuntimeError("Angel One session unavailable; trade book cannot be confirmed")
        try:
            response = await asyncio.to_thread(self._smart_api.tradeBook)
            if not response or not response.get("status"):
                raise RuntimeError("Angel One trade book did not confirm success")
            out: List[BrokerTradeRecord] = []
            for row in response.get("data") or []:
                trade_id = str(row.get("tradeid") or "")
                order_id = str(row.get("orderid") or "")
                if not trade_id:
                    # Angel exposes no stable trade ID in this malformed row; fallback is identity-explicit.
                    trade_id = "fallback:" + ":".join([
                        order_id, str(row.get("tradingsymbol", "")),
                        str(row.get("filltimestamp") or row.get("filltime") or ""),
                        str(row.get("filledshares") or row.get("quantity") or ""),
                        str(row.get("fillprice") or row.get("averageprice") or ""),
                    ])
                timestamp_raw = row.get("filltimestamp") or row.get("filltime") or row.get("exchtime")
                try:
                    fill_time = datetime.fromisoformat(str(timestamp_raw).replace("Z", "+00:00")) if timestamp_raw else datetime.now()
                except ValueError:
                    fill_time = datetime.now()
                redacted = {k: v for k, v in row.items() if k.lower() not in {
                    "apikey", "accesstoken", "jwt", "password", "totp", "secret", "authorization"
                }}
                side = BrokerOrderSide.BUY if str(row.get("transactiontype", "BUY")).upper() == "BUY" else BrokerOrderSide.SELL
                out.append(BrokerTradeRecord(
                    broker_name="ANGELONE", account_key=str(self.client_id or "UNKNOWN"),
                    broker_trade_id=trade_id, broker_order_id=order_id,
                    exchange=str(row.get("exchange", "NFO")), trading_symbol=str(row.get("tradingsymbol", "")),
                    transaction_side=side, filled_quantity=int(float(row.get("filledshares") or row.get("quantity") or 0)),
                    fill_price=Decimal(str(row.get("fillprice") or row.get("averageprice") or "0")),
                    fill_timestamp=fill_time, product_type=str(row.get("producttype") or "MIS"),
                    raw_response=redacted, identity_is_fallback=not bool(row.get("tradeid")),
                ))
            return out
        except Exception as exc:
            raise RuntimeError("Angel One trade book unavailable; fail-closed reconciliation required") from exc

    # ------------------------------------------------------------------
    # Logout / cleanup
    # ------------------------------------------------------------------
    async def logout(self) -> bool:
        """Terminates the Angel One session."""
        if self._market_stream:
            self._market_stream.close()
        if not self._smart_api:
            return True
        try:
            await asyncio.to_thread(self._smart_api.terminateSession, self.client_id)
            logger.info("Angel One session terminated.")
            return True
        except Exception as e:
            logger.warning(f"Angel One logout error: {e}")
            return False
