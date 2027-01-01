"""
src/brokers/kotakneo/adapter.py
Kotak Neo Trade API v2 adapter conforming to IBrokerAdapter.
"""
import asyncio
import csv
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import io
import json
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import httpx

from src.brokers.base import IBrokerAdapter
from src.brokers.kotakneo.auth import KotakNeoAuthenticator, KotakNeoSession, resolve_sfeed_url
from src.brokers.models import (
    quote_timestamp,
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerOrderSide,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    BrokerOrderType,
    BrokerPosition,
    BrokerTradeRecord,
    InstrumentInfo,
    OrderStatusInfo,
    Quote,
)

logger = logging.getLogger("TradeBot.KotakNeoAdapter")

NSE_1980_EPOCH_OFFSET = 315513000
_SYMBOL_DATE_RE = re.compile(r"(\d{2}[A-Z]{3}\d{2,4})")


def _to_decimal(value: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
    if value in (None, "", "--"):
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    if value in (None, "", "--"):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_expiry(raw_str: str, raw_epoch: str, symbol: str) -> Optional[datetime]:
    if raw_str:
        for fmt in ("%d%b%Y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(raw_str.upper(), fmt)
            except ValueError:
                continue
    if raw_epoch:
        try:
            ts = int(float(raw_epoch))
            if ts > 0:
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                if dt.year < 2020:
                    dt = datetime.fromtimestamp(ts + NSE_1980_EPOCH_OFFSET, tz=timezone.utc)
                return datetime(dt.year, dt.month, dt.day)
        except (OSError, OverflowError, ValueError):
            pass
    match = _SYMBOL_DATE_RE.search(symbol.upper())
    if match:
        token = match.group(1)
        for fmt in ("%d%b%Y", "%d%b%y"):
            try:
                return datetime.strptime(token, fmt)
            except ValueError:
                continue
    return None


def _parse_strike(raw_strike: str, symbol: str, is_option: bool) -> Optional[Decimal]:
    val = _to_decimal(raw_strike)
    if val is None or val <= 0 or not is_option:
        return None
    sym_upper = symbol.upper()
    scaled = (val / Decimal("100")).normalize()
    for candidate in (val, scaled):
        if candidate == candidate.to_integral_value():
            cand_str = str(int(candidate))
            if re.search(rf"(?<!\d){re.escape(cand_str)}(?:CE|PE|\.|$)", sym_upper):
                return candidate
    # Kotak nse_fo typically encodes option strikes scaled by 100 (e.g. 2500000 -> 25000).
    if val >= Decimal("100000"):
        return scaled
    return val


def _parse_kotak_csv(csv_text: str, segment: str, exchange: str) -> Tuple[List[InstrumentInfo], Dict[str, str]]:
    """Parse Kotak Neo scrip master CSV in a worker thread without blocking the event loop."""
    parsed: List[InstrumentInfo] = []
    token_map: Dict[str, str] = {}
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader, None)
    if not header:
        return parsed, token_map

    col = {h.strip().rstrip(";"): idx for idx, h in enumerate(header) if h and h.strip()}
    idx_sym = col.get("pTrdSymbol")
    idx_tok = col.get("pSymbol")
    if idx_sym is None or idx_tok is None:
        return parsed, token_map

    idx_exch = col.get("pExchSeg")
    idx_name = col.get("pSymbolName")
    idx_inst = col.get("pInstType")
    idx_opt = col.get("pOptionType")
    idx_tick = col.get("dTickSize")
    idx_lot = col.get("lLotSize")
    idx_strike = col.get("dStrikePrice")
    idx_exp_str = col.get("pExpiryDate")
    idx_exp_epoch = col.get("lExpiryDate")
    n_cols = len(header)

    expiry_cache: Dict[Tuple[str, str, str], Optional[datetime]] = {}
    tick_cache: Dict[Tuple[str, bool], Decimal] = {}
    zero_price = Decimal("0.0")
    default_tick = Decimal("0.05")
    one = Decimal("1")
    hundred = Decimal("100")

    def _cell(row: List[str], idx: Optional[int]) -> str:
        if idx is None or idx >= len(row):
            return ""
        return row[idx].strip()

    for row in reader:
        if len(row) < 2:
            continue
        if len(row) > n_cols:
            pass
        row_seg = _cell(row, idx_exch).lower() or segment
        if row_seg != segment:
            continue
        symbol = _cell(row, idx_sym)
        token_str = _cell(row, idx_tok)
        if not symbol or not token_str:
            continue

        name = _cell(row, idx_name)
        inst_type = _cell(row, idx_inst).upper()
        opt_type = _cell(row, idx_opt).upper()
        is_option = opt_type in ("CE", "PE") or inst_type in ("OPTIDX", "OPTSTK")

        if opt_type in ("CE", "PE"):
            canon_type = opt_type
        elif is_option:
            sym_u = symbol.upper()
            if sym_u.endswith("CE"):
                canon_type = "CE"
            elif sym_u.endswith("PE"):
                canon_type = "PE"
            else:
                canon_type = inst_type
        elif inst_type in ("FUTIDX", "FUTSTK", "FUTCOM", "FUTCUR"):
            canon_type = "FUT"
        else:
            canon_type = inst_type or "EQ"

        raw_tick = _cell(row, idx_tick)
        tick_key = (raw_tick, is_option)
        tick = tick_cache.get(tick_key)
        if tick is None:
            tick = _to_decimal(raw_tick, default_tick) or default_tick
            if tick >= one and is_option:
                tick = tick / hundred
            tick_cache[tick_key] = tick

        lot_size = max(1, _to_int(_cell(row, idx_lot), 1))
        strike = _parse_strike(_cell(row, idx_strike), symbol, is_option) if is_option else None

        exp_str = _cell(row, idx_exp_str)
        exp_epoch = _cell(row, idx_exp_epoch)
        exp_key = (exp_str, exp_epoch, "" if (exp_str or exp_epoch) else symbol)
        if exp_key in expiry_cache:
            expiry = expiry_cache[exp_key]
        else:
            expiry = _parse_expiry(exp_str, exp_epoch, symbol)
            expiry_cache[exp_key] = expiry

        token_int = _to_int(token_str, 0)
        parsed.append(
            InstrumentInfo(
                instrument_token=token_int,
                exchange_token=token_int,
                tradingsymbol=symbol,
                name=name,
                last_price=zero_price,
                expiry=expiry,
                strike=strike,
                tick_size=tick,
                lot_size=lot_size,
                instrument_type=canon_type,
                segment=row_seg,
                exchange=exchange,
            )
        )
        token_map[symbol] = token_str

    return parsed, token_map


def _map_order_status(raw_status: Any) -> BrokerOrderStatus:
    raw = str(raw_status or "").strip().lower()
    if raw in ("complete", "completed", "traded", "filled"):
        return BrokerOrderStatus.COMPLETE
    if "partial" in raw:
        return BrokerOrderStatus.PARTIALLY_FILLED
    if "reject" in raw:
        return BrokerOrderStatus.REJECTED
    if raw in ("cancelled", "canceled"):
        return BrokerOrderStatus.CANCELLED
    if "trigger pending" in raw or raw in ("sl pending", "after market order trigger pending"):
        return BrokerOrderStatus.TRIGGER_PENDING
    if raw in (
        "open",
        "pending",
        "open pending",
        "modify pending",
        "cancel pending",
        "put order req received",
        "validation pending",
        "after market order req received",
        "requested",
    ):
        return BrokerOrderStatus.OPEN
    return BrokerOrderStatus.UNKNOWN


class KotakNeoBrokerAdapter(IBrokerAdapter):
    """Kotak Neo Trade API v2 REST adapter."""

    TO_NEO_SEGMENT = {
        "NSE": "nse_cm",
        "NFO": "nse_fo",
        "BSE": "bse_cm",
        "BFO": "bse_fo",
        "MCX": "mcx_fo",
        "CDS": "cde_fo",
    }
    FROM_NEO_SEGMENT = {v: k for k, v in TO_NEO_SEGMENT.items()}

    ORDER_TYPE_MAP = {
        BrokerOrderType.MARKET: "MKT",
        BrokerOrderType.LIMIT: "L",
        BrokerOrderType.SL_LIMIT: "SL",
        BrokerOrderType.SL_MARKET: "SL-M",
    }
    SIDE_MAP = {
        BrokerOrderSide.BUY: "B",
        BrokerOrderSide.SELL: "S",
    }

    def __init__(
        self,
        api_key: str,
        ucc: str,
        mobile_number: str,
        mpin: str,
        totp_secret: str,
        login_base_url: str = "https://mis.kotaksecurities.com",
        use_websocket: bool = True,
        stream_max_age_seconds: float = 10.0,
    ):
        self.api_key = api_key.strip()
        self.ucc = ucc.strip()
        self.use_websocket = bool(use_websocket)
        self._stream_max_age_seconds = max(1.0, float(stream_max_age_seconds))
        self.auth = KotakNeoAuthenticator(
            api_key=api_key,
            ucc=ucc,
            mobile_number=mobile_number,
            mpin=mpin,
            totp_secret=totp_secret,
            login_base_url=login_base_url,
        )
        self._session: Optional[KotakNeoSession] = None
        self._client: Optional[httpx.AsyncClient] = None
        self._instruments_cache: List[InstrumentInfo] = []
        self._instruments_loaded_on: Optional[date] = None
        self._instruments_exchange: Optional[str] = None
        self._symbol_token_map: Dict[str, str] = {}
        self._order_meta: Dict[str, Dict[str, str]] = {}
        self._auth_lock = asyncio.Lock()
        self._market_stream = None
        self.quote_diagnostics = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0, connect=5.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    def _to_segment(self, exchange: str) -> str:
        norm = str(exchange or "NFO").strip()
        if norm.lower() in self.FROM_NEO_SEGMENT:
            return norm.lower()
        return self.TO_NEO_SEGMENT.get(norm.upper(), "nse_fo")

    def _from_segment(self, segment: str) -> str:
        return self.FROM_NEO_SEGMENT.get(str(segment or "").strip().lower(), str(segment or "NFO").upper())

    def _trading_headers(self) -> Dict[str, str]:
        if self._session is None:
            raise RuntimeError("Kotak Neo session is not authenticated.")
        return {
            "accept": "application/json",
            "Auth": self._session.session_token,
            "Sid": self._session.session_sid,
            "neo-fin-key": "neotradeapi",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def _data_headers(self) -> Dict[str, str]:
        return {
            "accept": "application/json",
            "Authorization": self.api_key,
            "Content-Type": "application/json",
        }

    @staticmethod
    def _is_session_error(payload: Any) -> bool:
        if not isinstance(payload, dict) or payload.get("stat") != "Not_Ok":
            return False
        msg = str(payload.get("emsg") or payload.get("message") or payload.get("errMsg") or "").lower()
        return any(k in msg for k in ("session", "token", "unauthorized", "invalid auth", "expired", "relogin"))

    async def _reauthenticate_once(self) -> bool:
        async with self._auth_lock:
            logger.warning("Kotak Neo session expired/unauthorized; refreshing session.")
            return await self.authenticate()

    async def _post_jdata(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self._session is None:
            raise RuntimeError("Kotak Neo session is not authenticated.")
        for attempt in range(2):
            url = f"{self._session.base_url}{path}"
            resp = await self._http().post(
                url,
                headers=self._trading_headers(),
                data={"jData": json.dumps(payload, separators=(",", ":"))},
            )
            if resp.status_code in (401, 403) and attempt == 0:
                if await self._reauthenticate_once():
                    continue
            resp.raise_for_status()
            body = resp.json()
            if attempt == 0 and path != "/quick/order/rule/ms/place" and self._is_session_error(body):
                if await self._reauthenticate_once():
                    continue
            return body if isinstance(body, dict) else {"data": body}
        raise RuntimeError("Kotak Neo request failed after session refresh.")

    async def _get_trading(self, path: str) -> Dict[str, Any]:
        if self._session is None:
            raise RuntimeError("Kotak Neo session is not authenticated.")
        for attempt in range(2):
            url = f"{self._session.base_url}{path}"
            headers = {
                "accept": "application/json",
                "Auth": self._session.session_token,
                "Sid": self._session.session_sid,
                "neo-fin-key": "neotradeapi",
            }
            resp = await self._http().get(url, headers=headers)
            if resp.status_code in (401, 403) and attempt == 0:
                if await self._reauthenticate_once():
                    continue
            resp.raise_for_status()
            body = resp.json()
            if attempt == 0 and self._is_session_error(body):
                if await self._reauthenticate_once():
                    continue
            return body if isinstance(body, dict) else {"data": body}
        raise RuntimeError("Kotak Neo request failed after session refresh.")

    # ------------------------------------------------------------------ auth
    async def authenticate(self) -> bool:
        prior_stream = self._market_stream
        prior_subs = prior_stream.desired_subscriptions() if prior_stream is not None else []
        try:
            self._session = await self.auth.create_session(client=self._http())
            if self.use_websocket:
                from src.brokers.kotakneo.market_stream import KotakNeoMarketStream

                if prior_stream is not None:
                    prior_stream.close()
                stream = KotakNeoMarketStream(
                    session_token=self._session.session_token,
                    session_sid=self._session.session_sid,
                    ucc=self._session.ucc,
                    url=resolve_sfeed_url(self._session),
                )
                if prior_subs:
                    stream.subscribe_items(prior_subs)
                    stream.start()
                self._market_stream = stream
            elif prior_stream is not None:
                prior_stream.close()
                self._market_stream = None
            return True
        except Exception as exc:
            logger.error("Kotak Neo authentication failed: %s", exc)
            self._session = None
            return False

    async def logout(self) -> None:
        if self._market_stream is not None:
            try:
                self._market_stream.close()
            except Exception:
                pass
            self._market_stream = None
        if self._session is not None:
            try:
                await self._post_jdata("/quick/user/logout", {})
            except Exception as exc:
                logger.warning("Kotak Neo logout call failed: %s", exc)
            self._session = None
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ instruments
    async def get_instruments(self, exchange: str = "NFO") -> List[InstrumentInfo]:
        exchange = str(exchange or "NFO").upper()
        if (
            self._instruments_cache
            and self._instruments_loaded_on == date.today()
            and self._instruments_exchange == exchange
        ):
            return self._instruments_cache

        if self._session is None:
            logger.error("Cannot load Kotak Neo instruments before authentication.")
            return []

        segment = self._to_segment(exchange)
        from config.settings import BASE_DIR

        cache_path = BASE_DIR / "data" / f"kotakneo_instruments_{segment}.csv"
        csv_text = ""

        if cache_path.exists() and cache_path.stat().st_size > 0:
            try:
                if datetime.fromtimestamp(cache_path.stat().st_mtime).date() == date.today():
                    csv_text = await asyncio.to_thread(cache_path.read_text, encoding="utf-8")
                    logger.info("Loaded Kotak Neo scrip master from today's local cache (%s).", segment)
            except OSError:
                csv_text = ""

        if not csv_text:
            try:
                paths_resp = await self._http().get(
                    f"{self._session.base_url}/script-details/1.0/masterscrip/file-paths",
                    headers=self._data_headers(),
                )
                paths_resp.raise_for_status()
                paths_json = paths_resp.json()
                data_block = paths_json.get("data") if isinstance(paths_json, dict) else None
                if not isinstance(data_block, dict):
                    data_block = paths_json if isinstance(paths_json, dict) else {}
                files_paths = data_block.get("filesPaths") or []
                target_url = next(
                    (str(u) for u in files_paths if f"/{segment}" in str(u).lower() or f"{segment}." in str(u).lower()),
                    None,
                )
                if not target_url:
                    raise RuntimeError(f"No scrip master path returned for segment {segment}")
                csv_resp = await self._http().get(target_url, timeout=45.0)
                csv_resp.raise_for_status()
                raw_bytes = csv_resp.content
                csv_text = await asyncio.to_thread(raw_bytes.decode, "utf-8", "replace")
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(cache_path.write_bytes, raw_bytes)
                logger.info("Downloaded Kotak Neo scrip master for %s (%s).", exchange, segment)
            except Exception as exc:
                logger.warning("Failed downloading Kotak Neo scrip master (%s); trying local cache.", exc)
                if cache_path.exists():
                    csv_text = await asyncio.to_thread(cache_path.read_text, encoding="utf-8")
                else:
                    logger.error("No Kotak Neo local instrument cache available for %s.", segment)
                    return []

        parsed, token_map = await asyncio.to_thread(_parse_kotak_csv, csv_text, segment, exchange)
        self._symbol_token_map.update(token_map)
        self._instruments_cache = parsed
        self._instruments_loaded_on = date.today()
        self._instruments_exchange = exchange
        logger.info("Parsed %d Kotak Neo %s instruments.", len(parsed), exchange)
        return self._instruments_cache

    def get_spot_instrument(self, underlying: str) -> Optional[InstrumentInfo]:
        from src.data.index_spot import spot_instrument

        return spot_instrument(underlying, "kotakneo")

    # ------------------------------------------------------------------ market data
    def _stream_item(self, inst: InstrumentInfo) -> Tuple[str, str, str]:
        seg = self._to_segment(inst.exchange)
        if inst.instrument_type == "INDEX":
            return (seg, inst.tradingsymbol, "index")
        identifier = self._symbol_token_map.get(inst.tradingsymbol) or str(inst.instrument_token)
        return (seg, identifier, "scrips")

    async def get_quotes(self, instruments: Iterable[InstrumentInfo]) -> Dict[str, Quote]:
        """Return live Kotak SFeed WebSocket quotes when enabled, or REST quotes otherwise."""
        inst_list = [i for i in instruments if i is not None]
        if not inst_list:
            return {}
        if self._market_stream is not None:
            return await self._get_stream_quotes(inst_list)
        return await self.get_rest_quotes(inst_list)

    async def _get_stream_quotes(self, inst_list: List[InstrumentInfo]) -> Dict[str, Quote]:
        stream = self._market_stream
        if stream is None:
            return {}
        try:
            st = stream.status()
            if not st["started"]:
                stream.start()
            items = [self._stream_item(inst) for inst in inst_list]
            had_ticks = stream.has_any_cached(items) if hasattr(stream, "has_any_cached") else True
            added_count = stream.subscribe_items(items) or 0
            if not st["connected"] and not st.get("connected_once", False) and not st.get("last_error"):
                await asyncio.to_thread(stream._started.wait, 5.0)
            if stream.status()["connected"] and (added_count > 0 or not had_ticks):
                await asyncio.to_thread(stream.wait_for_items, items, self._stream_max_age_seconds, 1.5)
            out: Dict[str, Quote] = {}
            for inst, (seg, identifier, intent) in zip(inst_list, items):
                is_index = intent == "index"
                tick = stream.snapshot(seg, identifier, self._stream_max_age_seconds, is_index=is_index)
                if tick is None:
                    continue
                if self.quote_diagnostics:
                    try:
                        ts_str = str(tick.raw_timestamp) if tick.raw_timestamp else ""
                        self.quote_diagnostics.raw(
                            inst.tradingsymbol,
                            {"ltp": str(tick.ltp), "lstup_time": ts_str, "timestamp": ts_str},
                            "sfeed_ws",
                            tick.observed_at,
                            datetime.fromtimestamp(tick.received_at, timezone.utc),
                        )
                    except Exception as exc:
                        logger.warning("Quote diagnostics skipped (%s)", type(exc).__name__)
                out[inst.tradingsymbol] = Quote(
                    symbol=inst.tradingsymbol,
                    ltp=tick.ltp,
                    open=tick.open_price,
                    observed_at=tick.observed_at,
                    bid=tick.bid,
                    ask=tick.ask,
                    depth_qty=tick.depth_qty,
                )
            return out
        except Exception as exc:
            logger.error("Kotak Neo WebSocket quote read failed: %s", exc, exc_info=True)
            return {}

    async def reconcile_market_data(self, instruments: Iterable[InstrumentInfo]) -> None:
        """Reconcile Kotak Neo WebSocket subscriptions to the engine's desired set."""
        if self._market_stream is None:
            return
        desired = [self._stream_item(inst) for inst in instruments if inst is not None]
        self._market_stream.reconcile(desired)

    def market_stream_status(self) -> dict:
        if self._market_stream is not None:
            return self._market_stream.status()
        if not self.use_websocket:
            return {
                "started": False,
                "connected": False,
                "subscribed_instruments": 0,
                "cached_ticks": 0,
                "last_message_age_seconds": None,
                "last_error": "WebSocket disabled (REST mode)",
            }
        return {
            "started": False,
            "connected": False,
            "subscribed_instruments": 0,
            "cached_ticks": 0,
            "last_message_age_seconds": None,
            "last_error": "Not authenticated",
        }

    async def get_rest_quotes(self, instruments: Iterable[InstrumentInfo]) -> Dict[str, Quote]:
        if self._session is None:
            return {}
        inst_list = [i for i in instruments if i is not None]
        if not inst_list:
            return {}

        query_to_inst: Dict[str, InstrumentInfo] = {}
        queries: List[str] = []
        for inst in inst_list:
            seg = self._to_segment(inst.exchange)
            if inst.instrument_type == "INDEX":
                identifier = inst.tradingsymbol
            else:
                identifier = self._symbol_token_map.get(inst.tradingsymbol) or str(inst.instrument_token)
            key = f"{seg}|{identifier}"
            if key not in query_to_inst:
                query_to_inst[key] = inst
                queries.append(key)

        out: Dict[str, Quote] = {}
        for i in range(0, len(queries), 25):
            batch = queries[i : i + 25]
            encoded = ",".join(quote(q, safe="|") for q in batch)
            payload = None
            for attempt in range(2):
                url = f"{self._session.base_url}/script-details/1.0/quotes/neosymbol/{encoded}/all"
                try:
                    resp = await self._http().get(url, headers=self._data_headers(), timeout=5.0)
                    if resp.status_code in (401, 403) and attempt == 0 and await self._reauthenticate_once():
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    if attempt == 0 and self._is_session_error(payload) and await self._reauthenticate_once():
                        continue
                    break
                except Exception as exc:
                    logger.warning("Kotak Neo quote fetch failed: %s", exc)
                    payload = None
                    break
            if payload is None:
                continue

            rows = payload if isinstance(payload, list) else payload.get("data", []) if isinstance(payload, dict) else []
            received_at = datetime.now(timezone.utc) if self.quote_diagnostics else None
            for row in rows:
                if not isinstance(row, dict):
                    continue
                seg = str(row.get("exchange") or "").lower()
                tok = str(row.get("exchange_token") or "")
                disp = str(row.get("display_symbol") or "")
                matched = (
                    query_to_inst.get(f"{seg}|{tok}")
                    or query_to_inst.get(f"{seg}|{disp}")
                    or next((x for x in inst_list if x.tradingsymbol == disp or str(x.instrument_token) == tok), None)
                )
                if matched is None:
                    continue

                ltp = _to_decimal(row.get("ltp"))
                timestamp_field, observed_at = next(((key, parsed) for key in ("lstup_time", "last_updated", "timestamp", "last_traded_time")
                                                    if (parsed := quote_timestamp(row.get(key))) is not None), (None, None))
                if self.quote_diagnostics:
                    try:
                        self.quote_diagnostics.raw(matched.tradingsymbol, row, timestamp_field, observed_at, received_at,
                                                   "Missing or nonpositive LTP" if ltp is None or ltp <= 0 else None)
                    except Exception as exc:
                        logger.warning("Quote diagnostics skipped (%s)", type(exc).__name__)
                if ltp is None or ltp <= 0:
                    continue
                ohlc = row.get("ohlc") if isinstance(row.get("ohlc"), dict) else {}
                open_px = next(
                    (
                        cand for cand in (
                            _to_decimal(ohlc.get("open")),
                            _to_decimal(row.get("open_price")),
                            _to_decimal(row.get("open")),
                        )
                        if cand is not None and cand > 0
                    ),
                    None,
                )

                depth = row.get("depth") if isinstance(row.get("depth"), dict) else {}
                buys = depth.get("buy") if isinstance(depth.get("buy"), list) else []
                sells = depth.get("sell") if isinstance(depth.get("sell"), list) else []
                bid = _to_decimal(buys[0].get("price")) if buys and isinstance(buys[0], dict) else None
                ask = _to_decimal(sells[0].get("price")) if sells and isinstance(sells[0], dict) else None
                if bid is not None and bid <= 0:
                    bid = None
                if ask is not None and ask <= 0:
                    ask = None
                depth_qty: Optional[int] = None
                if buys and sells and isinstance(buys[0], dict) and isinstance(sells[0], dict):
                    depth_qty = _to_int(buys[0].get("quantity")) + _to_int(sells[0].get("quantity"))

                out[matched.tradingsymbol] = Quote(
                    symbol=matched.tradingsymbol,
                    ltp=ltp,
                    open=open_px,
                    observed_at=observed_at,
                    bid=bid,
                    ask=ask,
                    depth_qty=depth_qty,
                )
        return out

    # ------------------------------------------------------------------ funds & portfolio
    async def get_available_margin(self) -> Decimal:
        if self._session is None:
            return Decimal("0.0")
        try:
            res = await self._post_jdata("/quick/user/limits", {"seg": "ALL", "exch": "ALL", "prod": "ALL"})
            if isinstance(res, dict) and res.get("stat") == "Not_Ok":
                return Decimal("0.0")
            val = res.get("Net") or res.get("availableMargin") or res.get("Cash")
            if val is None and isinstance(res.get("data"), list) and res["data"]:
                first = res["data"][0]
                if isinstance(first, dict):
                    val = first.get("Net") or first.get("availableMargin") or first.get("cash")
            return _to_decimal(val, Decimal("0.0")) or Decimal("0.0")
        except Exception as exc:
            logger.error("Error fetching Kotak Neo limits: %s", exc)
            return Decimal("0.0")

    async def get_positions(self) -> List[BrokerPosition]:
        if self._session is None:
            raise RuntimeError("Kotak Neo session unavailable; positions cannot be confirmed.")
        res = await self._get_trading("/quick/user/positions")
        if res.get("stat") == "Not_Ok":
            raise RuntimeError(f"Kotak Neo positions error: {res.get('emsg') or res}")
        out: List[BrokerPosition] = []
        for row in res.get("data") or []:
            if not isinstance(row, dict):
                continue
            net_qty = (_to_int(row.get("cfBuyQty")) + _to_int(row.get("flBuyQty"))) - (
                _to_int(row.get("cfSellQty")) + _to_int(row.get("flSellQty"))
            )
            if net_qty == 0 and row.get("qty") not in (None, "", "0", 0):
                net_qty = _to_int(row.get("qty"))
            avg_px = _to_decimal(row.get("buyAmt"), Decimal("0")) or Decimal("0")
            if net_qty > 0 and _to_int(row.get("flBuyQty")) + _to_int(row.get("cfBuyQty")) > 0:
                total_buy_qty = _to_int(row.get("cfBuyQty")) + _to_int(row.get("flBuyQty"))
                total_buy_amt = _to_decimal(row.get("cfBuyAmt"), Decimal("0")) + _to_decimal(row.get("buyAmt"), Decimal("0"))
                avg_px = (total_buy_amt / Decimal(total_buy_qty)) if total_buy_qty > 0 else Decimal("0")
            elif net_qty < 0 and (_to_int(row.get("cfSellQty")) + _to_int(row.get("flSellQty"))) > 0:
                total_sell_qty = _to_int(row.get("cfSellQty")) + _to_int(row.get("flSellQty"))
                total_sell_amt = _to_decimal(row.get("cfSellAmt"), Decimal("0")) + _to_decimal(row.get("sellAmt"), Decimal("0"))
                avg_px = (total_sell_amt / Decimal(total_sell_qty)) if total_sell_qty > 0 else Decimal("0")
            ltp = _to_decimal(row.get("ltp"), avg_px) or avg_px
            pnl = _to_decimal(row.get("rpnl"), Decimal("0")) or Decimal("0")
            out.append(
                BrokerPosition(
                    tradingsymbol=str(row.get("trdSym") or ""),
                    exchange=self._from_segment(str(row.get("exSeg") or "nse_fo")),
                    instrument_token=_to_int(row.get("tok"), 0),
                    quantity=net_qty,
                    average_price=avg_px,
                    last_price=ltp,
                    pnl=pnl,
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    async def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
        if self._session is None:
            return BrokerOrderResponse(
                order_id="",
                status=BrokerOrderStatus.REJECTED,
                message="Kotak Neo session not initialised. Call authenticate() first.",
            )

        segment = self._to_segment(request.exchange)
        product = "MIS"
        order_type = self.ORDER_TYPE_MAP[request.order_type]
        side = self.SIDE_MAP[request.transaction_type]
        price_str = f"{float(request.price):.2f}" if request.price is not None else "0"
        trigger_str = f"{float(request.trigger_price):.2f}" if request.trigger_price is not None else "0"

        jdata = {
            "am": "NO",
            "dq": "0",
            "es": segment,
            "mp": "0",
            "pc": product,
            "pf": "N",
            "pr": price_str,
            "pt": order_type,
            "qt": str(request.quantity),
            "rt": "DAY",
            "tp": trigger_str,
            "ts": request.tradingsymbol,
            "tt": side,
        }
        try:
            res = await self._post_jdata("/quick/order/rule/ms/place", jdata)
            if res.get("stat") == "Ok" and res.get("nOrdNo"):
                order_id = str(res["nOrdNo"])
                token = self._symbol_token_map.get(request.tradingsymbol, "")
                self._order_meta[order_id] = {
                    "es": segment,
                    "ts": request.tradingsymbol,
                    "tk": token,
                    "tt": side,
                    "pc": product,
                    "pt": order_type,
                    "qt": str(request.quantity),
                    "pr": price_str,
                    "tp": trigger_str,
                }
                return BrokerOrderResponse(
                    order_id=order_id,
                    status=BrokerOrderStatus.OPEN,
                    message="Order placed on Kotak Neo",
                )
            if res.get("stat") == "Not_Ok" and not res.get("nOrdNo"):
                return BrokerOrderResponse(
                    order_id="", status=BrokerOrderStatus.REJECTED,
                    message=str(res.get("emsg") or res.get("message") or "Order rejected by Kotak Neo"),
                )
            return BrokerOrderResponse(order_id="", status=BrokerOrderStatus.UNKNOWN,
                                       message="Unrecognized or incomplete order placement response")
        except Exception as exc:
            logger.error("Kotak Neo place_order outcome unknown: %s", type(exc).__name__)
            return BrokerOrderResponse(order_id="", status=BrokerOrderStatus.UNKNOWN,
                                       message=f"Order placement outcome unknown ({type(exc).__name__})")

    async def _resolve_order_meta(self, order_id: str) -> Optional[Dict[str, str]]:
        meta = self._order_meta.get(order_id)
        if meta is not None:
            return meta
        try:
            book = await self.get_order_book()
            for row in book:
                if row.order_id == order_id:
                    return {
                        "es": self._to_segment(row.exchange),
                        "ts": row.tradingsymbol,
                        "tk": str(row.instrument_token or self._symbol_token_map.get(row.tradingsymbol, "")),
                        "tt": self.SIDE_MAP[row.transaction_type],
                        "pc": "MIS",
                        "pt": "SL" if row.trigger_price is not None else "L",
                        "qt": str(row.quantity),
                        "pr": f"{float(row.average_price):.2f}" if row.average_price is not None else "0",
                        "tp": f"{float(row.trigger_price):.2f}" if row.trigger_price is not None else "0",
                    }
        except Exception as exc:
            logger.warning("Could not recover Kotak Neo order metadata for %s: %s", order_id, exc)
        return None

    async def modify_order(
        self,
        order_id: str,
        price: Optional[Decimal] = None,
        trigger_price: Optional[Decimal] = None,
        quantity: Optional[int] = None,
    ) -> bool:
        if self._session is None:
            return False
        meta = await self._resolve_order_meta(order_id)
        if meta is None:
            logger.error("Cannot modify Kotak Neo order %s: missing order metadata.", order_id)
            return False

        pt = "SL" if (trigger_price is not None and price is not None) else (meta.get("pt", "SL-M") if trigger_price is not None else meta.get("pt", "L"))
        jdata = {
            "am": "NO",
            "dq": "0",
            "es": meta["es"],
            "mp": "0",
            "no": order_id,
            "pc": meta.get("pc", "MIS"),
            "pf": "N",
            "pr": f"{float(price):.2f}" if price is not None else meta.get("pr", "0"),
            "pt": pt,
            "qt": str(quantity) if quantity is not None else meta.get("qt", "1"),
            "rt": "DAY",
            "tk": meta.get("tk", ""),
            "tp": f"{float(trigger_price):.2f}" if trigger_price is not None else meta.get("tp", "0"),
            "ts": meta["ts"],
            "tt": meta["tt"],
            "vd": "DAY",
        }
        try:
            res = await self._post_jdata("/quick/order/vr/modify", jdata)
            if res.get("stat") == "Ok":
                meta.update({"pr": jdata["pr"], "tp": jdata["tp"], "qt": jdata["qt"], "pt": jdata["pt"]})
                return True
            logger.warning("Kotak Neo modify_order(%s) rejected: %s", order_id, res.get("emsg") or res.get("message") or res)
            return False
        except Exception as exc:
            logger.error("Kotak Neo modify_order(%s) failed: %s", order_id, exc)
            return False

    async def cancel_order(self, order_id: str) -> bool:
        if self._session is None:
            return False
        try:
            res = await self._post_jdata("/quick/order/cancel", {"on": order_id, "am": "NO"})
            if res.get("stat") == "Ok":
                return True
            logger.warning("Kotak Neo cancel_order(%s) rejected: %s", order_id, res.get("emsg") or res.get("message") or res)
            return False
        except Exception as exc:
            logger.error("Kotak Neo cancel_order(%s) failed: %s", order_id, exc)
            return False

    async def get_order_book(self) -> List[BrokerOrderSnapshot]:
        if self._session is None:
            raise RuntimeError("Kotak Neo session unavailable; order book cannot be confirmed.")
        res = await self._get_trading("/quick/user/orders")
        if res.get("stat") == "Not_Ok":
            raise RuntimeError(f"Kotak Neo order book error: {res.get('emsg') or res}")
        out: List[BrokerOrderSnapshot] = []
        for row in res.get("data") or []:
            if not isinstance(row, dict):
                continue
            side = BrokerOrderSide.BUY if str(row.get("trnsTp", "B")).upper() == "B" else BrokerOrderSide.SELL
            avg = _to_decimal(row.get("avgPrc"))
            if avg is not None and avg <= 0:
                avg = None
            trg = _to_decimal(row.get("trgPrc") or row.get("tp"))
            if trg is not None and trg <= 0:
                trg = None
            out.append(
                BrokerOrderSnapshot(
                    order_id=str(row.get("nOrdNo") or ""),
                    tradingsymbol=str(row.get("trdSym") or ""),
                    exchange=self._from_segment(str(row.get("exSeg") or "nse_fo")),
                    transaction_type=side,
                    quantity=_to_int(row.get("qty"), 0),
                    status=_map_order_status(row.get("ordSt")),
                    filled_qty=_to_int(row.get("fldQty"), 0),
                    average_price=avg,
                    trigger_price=trg,
                    tag=row.get("algId"),
                    instrument_token=_to_int(row.get("tok"), 0) or None,
                )
            )
        return out

    async def get_order_history(self) -> List[BrokerOrderSnapshot]:
        return await self.get_order_book()

    async def get_order_status(self, order_id: str) -> OrderStatusInfo:
        if self._session is None:
            return OrderStatusInfo(order_id=order_id, status=BrokerOrderStatus.UNKNOWN, message="Not authenticated")
        try:
            res = await self._post_jdata("/quick/order/history", {"nOrdNo": order_id})
            rows = [r for r in (res.get("data") or []) if isinstance(r, dict)]
            if rows:
                terminal_states = {
                    BrokerOrderStatus.COMPLETE,
                    BrokerOrderStatus.REJECTED,
                    BrokerOrderStatus.CANCELLED,
                }
                def _row_rank(r: Dict[str, Any]) -> tuple:
                    st = _map_order_status(r.get("ordSt"))
                    is_term = 2 if st in terminal_states else (1 if st == BrokerOrderStatus.PARTIALLY_FILLED else 0)
                    return (is_term, _to_int(r.get("fldQty"), 0))
                latest = max(rows, key=_row_rank)
                avg = _to_decimal(latest.get("avgPrc"))
                if avg is not None and avg <= 0:
                    avg = None
                return OrderStatusInfo(
                    order_id=order_id,
                    status=_map_order_status(latest.get("ordSt")),
                    filled_qty=_to_int(latest.get("fldQty"), 0),
                    average_price=avg,
                    message=str(latest.get("rejRsn") or ""),
                )
            book = await self.get_order_book()
            for row in book:
                if row.order_id == order_id:
                    return OrderStatusInfo(
                        order_id=order_id,
                        status=row.status,
                        filled_qty=row.filled_qty,
                        average_price=row.average_price,
                    )
            return OrderStatusInfo(order_id=order_id, status=BrokerOrderStatus.UNKNOWN)
        except Exception as exc:
            logger.error("Kotak Neo get_order_status(%s) failed: %s", order_id, exc)
            return OrderStatusInfo(order_id=order_id, status=BrokerOrderStatus.UNKNOWN, message=str(exc))

    async def get_trade_history(self) -> List[BrokerTradeRecord]:
        if self._session is None:
            raise RuntimeError("Kotak Neo session unavailable; trade book cannot be confirmed.")
        res = await self._get_trading("/quick/user/trades")
        if res.get("stat") == "Not_Ok":
            raise RuntimeError(f"Kotak Neo trade book error: {res.get('emsg') or res}")
        out: List[BrokerTradeRecord] = []
        for row in res.get("data") or []:
            if not isinstance(row, dict):
                continue
            avg = _to_decimal(row.get("avgPrc"), Decimal("0")) or Decimal("0")
            qty = _to_int(row.get("fldQty") or row.get("qty"), 0)
            if avg <= 0 or qty <= 0:
                continue
            raw_trade_id = row.get("exOrdId")
            order_id = str(row.get("nOrdNo") or "")
            trade_id = str(raw_trade_id) if raw_trade_id else f"fallback:{order_id}:{row.get('trdSym','')}:{row.get('exTm','')}:{qty}:{avg}"
            raw_ts = str(row.get("exTm") or "")
            fill_time = datetime.now()
            for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                if raw_ts:
                    try:
                        fill_time = datetime.strptime(raw_ts, fmt)
                        break
                    except ValueError:
                        continue
            redacted = {
                k: v for k, v in row.items()
                if str(k).lower() not in {"apikey", "accesstoken", "jwt", "password", "totp", "secret", "authorization", "auth", "sid", "mpin"}
            }
            out.append(
                BrokerTradeRecord(
                    broker_name="KOTAKNEO",
                    account_key=str(self.ucc or "UNKNOWN"),
                    broker_trade_id=trade_id,
                    broker_order_id=order_id,
                    exchange=self._from_segment(str(row.get("exSeg") or "nse_fo")),
                    trading_symbol=str(row.get("trdSym") or ""),
                    transaction_side=BrokerOrderSide.BUY if str(row.get("trnsTp", "B")).upper() == "B" else BrokerOrderSide.SELL,
                    filled_quantity=qty,
                    fill_price=avg,
                    fill_timestamp=fill_time,
                    product_type=str(row.get("prod") or "MIS"),
                    raw_response=redacted,
                    identity_is_fallback=not bool(raw_trade_id),
                )
            )
        return out
