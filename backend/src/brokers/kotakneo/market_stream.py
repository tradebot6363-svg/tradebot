"""
src/brokers/kotakneo/market_stream.py
Kotak Neo Trade API v2 SFeed (`native_batch`) WebSocket market-data stream.

Runs a dedicated daemon thread using websocket-client with verified TLS.
Control plane uses JSON text frames (auth, subscribeScrips, subscribeIndices,
snapshotScrips, snapshotIndices); data plane carries little-endian packed
binary batches decoded directly into Decimal Quotes without blocking the
TradingEngine event loop. No orders are sent from this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json
import logging
import re
import struct
import threading
import time
from typing import Callable, Dict, Iterable, Optional, Tuple

from src.brokers.kotakneo.auth import DEFAULT_SFEED_WEBSOCKET_URL, to_websocket_scheme
from src.brokers.models import quote_timestamp

logger = logging.getLogger("TradeBot.KotakNeoStream")

HEADER_SIZE = 9
DEFAULT_DIVIDER = 100

MSG_AUTH_RESPONSE_CODES = (1117, 1119)
MSG_SUBSCRIBE_ACK = 1109
MSG_INDEX = 7207
MSG_MARKET_PICTURE = 7208

LEVEL_MINI_TOUCH_LINE = 1
LEVEL_TOUCH_LINE = 4
LEVEL_DEPTH = 8
LEVEL_FULL_DEPTH = 16

EXCHANGE_NAME_TO_ID: Dict[str, int] = {
    "none": 0,
    "nse_cm": 1,
    "nse_fo": 2,
    "cde_fo": 3,
    "nse_com": 4,
    "bse_cm": 5,
    "bse_fo": 6,
    "bse_cd": 7,
    "bse_co": 8,
    "mcx_fo": 9,
    "ncd_co": 10,
}
EXCHANGE_ID_TO_NAME: Dict[int, str] = {v: k for k, v in EXCHANGE_NAME_TO_ID.items()}

_HEADER = struct.Struct("<HHbBBBB")
_U16 = struct.Struct("<H")
_INDEX_BODY = struct.Struct("<IiiiiiQiiidBi21s")
_MINI_BODY = struct.Struct("<IqIqIiiIBI")
_MP_BODY = struct.Struct("<IqqqqqIIIIIqIIIIhiIdiIIIIIBI")
_MP_FIXED_END = HEADER_SIZE + _MP_BODY.size  # 144 bytes
_DEPTH_ROW = struct.Struct("<qii")


@dataclass(frozen=True)
class KotakStreamTick:
    segment: str
    token: str
    ltp: Decimal
    open_price: Optional[Decimal]
    bid: Optional[Decimal]
    ask: Optional[Decimal]
    depth_qty: Optional[int]
    observed_at: Optional[datetime]
    received_at: float
    is_index: bool = False
    is_lite: bool = False
    name: str = ""
    raw_timestamp: Optional[int] = None


def _scale_price(raw_value: int, divider: int) -> Optional[Decimal]:
    if raw_value <= 0:
        return None
    scale = divider if divider and divider > 0 else DEFAULT_DIVIDER
    return Decimal(str(raw_value)) / Decimal(str(scale))


def _compact_index_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _decode_c_str(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()


def split_batch(frame: bytes) -> list[bytes]:
    """Split a batched binary WebSocket frame into individual SFeed packets."""
    packets: list[bytes] = []
    offset = 0
    total = len(frame)
    while offset + 2 <= total:
        size = _U16.unpack_from(frame, offset)[0]
        if size < HEADER_SIZE or offset + size > total:
            break
        packets.append(frame[offset : offset + size])
        offset += size
    return packets


def decode_packet(
    packet: bytes,
    dividers: Dict[int, int],
    received_at: Optional[float] = None,
) -> Optional[KotakStreamTick]:
    """Decode one de-framed SFeed binary packet into a KotakStreamTick, or None."""
    if len(packet) < HEADER_SIZE:
        return None
    (
        message_length,
        message_code,
        exchange_id,
        level,
        _auction_flag,
        _seq_no,
        _bitmask_length,
    ) = _HEADER.unpack_from(packet, 0)

    segment = EXCHANGE_ID_TO_NAME.get(exchange_id, str(exchange_id))
    divider = dividers.get(exchange_id) or DEFAULT_DIVIDER
    now_mono = received_at if received_at is not None else time.time()

    if message_code == MSG_INDEX:
        if len(packet) < HEADER_SIZE + _INDEX_BODY.size:
            return None
        (
            token,
            open_raw,
            _close_raw,
            _high_raw,
            _low_raw,
            index_raw,
            last_trade_time,
            _yearly_high,
            _yearly_low,
            _net_chg_pct,
            _market_cap,
            _precision,
            _multiplier,
            name_bytes,
        ) = _INDEX_BODY.unpack_from(packet, HEADER_SIZE)
        ltp = _scale_price(index_raw, divider)
        if ltp is None:
            return None
        ts_raw = int(last_trade_time) if last_trade_time and last_trade_time > 0 else 0
        observed_at = quote_timestamp(ts_raw) if ts_raw > 0 else None
        return KotakStreamTick(
            segment=segment,
            token=str(token),
            ltp=ltp,
            open_price=_scale_price(open_raw, divider),
            bid=None,
            ask=None,
            depth_qty=None,
            observed_at=observed_at,
            received_at=now_mono,
            is_index=True,
            name=_decode_c_str(name_bytes),
            raw_timestamp=ts_raw or None,
        )

    if level == LEVEL_MINI_TOUCH_LINE:
        if len(packet) < HEADER_SIZE + _MINI_BODY.size:
            return None
        (
            token,
            last_trade_time,
            ltp_raw,
            _last_trade_qty,
            _close_raw,
            _net_chg_pct,
            _net_chg,
            _market_lot,
            _precision,
            _multiplier,
        ) = _MINI_BODY.unpack_from(packet, HEADER_SIZE)
        ltp = _scale_price(ltp_raw, divider)
        if ltp is None:
            return None
        ts_raw = int(last_trade_time) if last_trade_time and last_trade_time > 0 else 0
        observed_at = quote_timestamp(ts_raw) if ts_raw > 0 else None
        return KotakStreamTick(
            segment=segment,
            token=str(token),
            ltp=ltp,
            open_price=None,
            bid=None,
            ask=None,
            depth_qty=None,
            observed_at=observed_at,
            received_at=now_mono,
            is_index=False,
            is_lite=True,
            raw_timestamp=ts_raw or None,
        )

    if level in (2, LEVEL_TOUCH_LINE, LEVEL_DEPTH, LEVEL_FULL_DEPTH):
        if len(packet) < _MP_FIXED_END:
            return None
        (
            token,
            _total_buy_qty,
            _total_sell_qty,
            _volume_today,
            last_trade_time,
            last_update_time,
            open_raw,
            _close_raw,
            _high_raw,
            _low_raw,
            ltp_raw,
            _last_trade_qty,
            _avg_trade_price,
            _indicative_close,
            buy_depth_count,
            sell_depth_count,
            _trading_status,
            _net_chg_pct,
            _open_interest,
            _total_traded_value,
            _net_chg,
            _upper_circuit,
            _lower_circuit,
            _yearly_high,
            _yearly_low,
            _market_lot,
            _precision,
            _multiplier,
        ) = _MP_BODY.unpack_from(packet, HEADER_SIZE)

        ltp = _scale_price(ltp_raw, divider)
        if ltp is None:
            return None

        # Sentinel normalization: never-updated instruments send negative 1900 epoch.
        lut = int(last_update_time) if last_update_time and last_update_time > 0 else 0
        ltt = int(last_trade_time) if last_trade_time and last_trade_time > 0 else 0
        ts_raw = max(lut, ltt)
        observed_at = quote_timestamp(ts_raw) if ts_raw > 0 else None

        if level == LEVEL_TOUCH_LINE:
            buy_n, sell_n = 1, 1
        else:
            buy_n = max(0, int(buy_depth_count))
            sell_n = max(0, int(sell_depth_count))

        buys: list[Tuple[int, int]] = []
        sells: list[Tuple[int, int]] = []
        offset = _MP_FIXED_END
        limit = min(message_length, len(packet))
        total_rows = buy_n + sell_n
        for idx in range(total_rows):
            if offset + _DEPTH_ROW.size > limit:
                break
            qty, px, _orders = _DEPTH_ROW.unpack_from(packet, offset)
            (buys if idx < buy_n else sells).append((int(qty), int(px)))
            offset += _DEPTH_ROW.size

        bid = _scale_price(buys[0][1], divider) if buys else None
        ask = _scale_price(sells[0][1], divider) if sells else None
        depth_qty: Optional[int] = None
        if buys and sells:
            depth_qty = max(0, buys[0][0]) + max(0, sells[0][0])

        return KotakStreamTick(
            segment=segment,
            token=str(token),
            ltp=ltp,
            open_price=_scale_price(open_raw, divider),
            bid=bid,
            ask=ask,
            depth_qty=depth_qty,
            observed_at=observed_at,
            received_at=now_mono,
            is_index=False,
            raw_timestamp=ts_raw or None,
        )

    return None


class KotakNeoMarketStream:
    """Thread-safe SFeed WebSocket market-data cache with automatic reconnect."""

    def __init__(
        self,
        session_token: str,
        session_sid: str,
        ucc: str,
        url: str = DEFAULT_SFEED_WEBSOCKET_URL,
        on_tick: Optional[Callable[[KotakStreamTick], None]] = None,
    ):
        self.session_token = session_token
        self.session_sid = session_sid
        self.ucc = ucc
        self.url = to_websocket_scheme(url or DEFAULT_SFEED_WEBSOCKET_URL)
        self.on_tick = on_tick

        self._lock = threading.RLock()
        self._ws = None
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._stopped = threading.Event()
        self._tick_event = threading.Event()
        self._connected_once = False
        self._session_authed = False
        # (segment, identifier, intent) where intent in {"scrips", "index"}
        self._subscribed: set[Tuple[str, str, str]] = set()
        self._ticks: Dict[Tuple[str, str], KotakStreamTick] = {}
        self._dividers: Dict[int, int] = {}
        self._trading_symbols: Dict[str, str] = {}
        self._last_error: Optional[str] = None
        self._last_message_at: Optional[float] = None

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if not self.session_token or not self.session_sid or not self.ucc:
                raise RuntimeError("Kotak Neo WebSocket session credentials are incomplete")
            self._stopped.clear()
            self._started.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="kotakneo-market-stream",
                daemon=True,
            )
            self._thread.start()

    def _build_auth_frame(self) -> dict:
        return {
            "user": self.ucc or "neome",
            "auth": self.session_sid or "1",
            "token": self.session_token,
            "format": "native_batch",
            "source": "NEOTRADEAPI",
            "platform": "Web",
            "version": "1.2.3",
            "sdk_version": 2,
            "sdk_date": "2026-08-07T09:41:17.667Z",
            "conn_req_time": int(time.time() * 1000),
            "sessionValidation": False,
        }

    def _run(self) -> None:
        """Maintain verified TLS WebSocket connection with exponential backoff."""
        delay = 1.0
        while not self._stopped.is_set():
            self._session_authed = False
            try:
                import websocket

                def on_open(wsapp):
                    self._last_error = None
                    try:
                        wsapp.send(json.dumps(self._build_auth_frame()))
                    except Exception as exc:
                        self._last_error = f"Auth send failed: {type(exc).__name__}"
                        self._started.clear()
                        logger.error("Kotak Neo SFeed auth send failed: %s", exc)

                def on_message(wsapp, message):
                    if isinstance(message, (bytes, bytearray)):
                        self._handle_binary_frame(bytes(message))
                    elif isinstance(message, str):
                        self._handle_text_frame(wsapp, message)

                def on_error(_wsapp, error):
                    self._last_error = str(error)[:300]
                    self._started.clear()
                    logger.error("Kotak Neo SFeed error: %s", self._last_error)

                def on_close(_wsapp, code, reason):
                    self._started.clear()
                    logger.warning("Kotak Neo SFeed closed: %s %s", code, reason)

                app = websocket.WebSocketApp(
                    self.url,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                self._ws = app
                app.run_forever(ping_interval=20, ping_timeout=8)
                if self._session_authed:
                    delay = 1.0
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"[:300]
                logger.exception("Kotak Neo WebSocket worker failed")
            finally:
                self._started.clear()
            if not self._stopped.is_set():
                self._stopped.wait(delay)
                delay = min(delay * 2.0, 30.0)

    def _handle_text_frame(self, wsapp, raw: str) -> None:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return

        code = data.get("message_code")
        if code in MSG_AUTH_RESPONSE_CODES:
            fmt = data.get("format")
            if fmt == "native_fallback":
                self._last_error = "Kotak SFeed server downgraded to native_fallback"
                self._started.clear()
                logger.error(self._last_error)
                try:
                    wsapp.close()
                except Exception:
                    pass
                return
            dividers: Dict[int, int] = {}
            for name, info in (data.get("exchanges") or {}).items():
                if not isinstance(info, dict):
                    continue
                exch_id = info.get("value", EXCHANGE_NAME_TO_ID.get(name))
                if exch_id is not None:
                    dividers[int(exch_id)] = int(info.get("divider") or DEFAULT_DIVIDER)
            with self._lock:
                self._dividers = dividers
                self._last_error = None
                self._connected_once = True
                self._session_authed = True
                try:
                    self._send_subscriptions(wsapp)
                except Exception as exc:
                    self._last_error = f"Initial subscribe failed: {type(exc).__name__}"
                    logger.error("Kotak Neo SFeed initial subscription failed: %s", exc)
                self._started.set()
            return

        if code == MSG_SUBSCRIBE_ACK:
            mapping = data.get("trading_symbols")
            if isinstance(mapping, dict):
                updated = False
                with self._lock:
                    for key, symbol in mapping.items():
                        if isinstance(key, str) and isinstance(symbol, str):
                            self._trading_symbols[key] = symbol
                            if "|" in key:
                                seg, tok = key.split("|", 1)
                                existing = self._ticks.get((seg.lower(), tok))
                                if existing is not None and existing.is_index:
                                    self._ticks[(seg.lower(), f"idx:{symbol.strip().lower()}")] = existing
                                    compact = _compact_index_key(symbol)
                                    if compact:
                                        self._ticks[(seg.lower(), f"idx_compact:{compact}")] = existing
                                    updated = True
                if updated:
                    self._tick_event.set()

    def _handle_binary_frame(self, frame: bytes) -> None:
        with self._lock:
            dividers = dict(self._dividers)
        now_mono = time.time()
        for packet in split_batch(frame):
            tick = decode_packet(packet, dividers, received_at=now_mono)
            if tick is not None:
                self._store_tick(tick)

    def _store_tick(self, tick: KotakStreamTick) -> None:
        with self._lock:
            if tick.is_lite:
                existing = self._ticks.get((tick.segment, tick.token))
                if tick.open_price is None and existing is not None and existing.open_price is not None:
                    tick = KotakStreamTick(
                        segment=tick.segment,
                        token=tick.token,
                        ltp=tick.ltp,
                        open_price=existing.open_price,
                        bid=tick.bid,
                        ask=tick.ask,
                        depth_qty=tick.depth_qty,
                        observed_at=tick.observed_at,
                        received_at=tick.received_at,
                        is_index=tick.is_index,
                        is_lite=tick.is_lite,
                        name=tick.name,
                        raw_timestamp=tick.raw_timestamp,
                    )
            self._ticks[(tick.segment, tick.token)] = tick
            if tick.is_index:
                if tick.name:
                    self._ticks[(tick.segment, f"idx:{tick.name.strip().lower()}")] = tick
                    compact = _compact_index_key(tick.name)
                    if compact:
                        self._ticks[(tick.segment, f"idx_compact:{compact}")] = tick
                alias = self._trading_symbols.get(f"{tick.segment}|{tick.token}")
                if alias:
                    self._ticks[(tick.segment, f"idx:{alias.strip().lower()}")] = tick
                    compact_alias = _compact_index_key(alias)
                    if compact_alias:
                        self._ticks[(tick.segment, f"idx_compact:{compact_alias}")] = tick
            self._last_message_at = tick.received_at
            self._tick_event.set()
        if self.on_tick:
            try:
                self.on_tick(tick)
            except Exception:
                pass

    @staticmethod
    def _build_control_frames(
        items: Iterable[Tuple[str, str, str]],
        action: str,
        include_snapshot: bool = False,
    ) -> list[str]:
        """Build SFeed control frames grouped by intent ('scrips' | 'index')."""
        grouped: Dict[str, list[str]] = {}
        for segment, identifier, intent in sorted(set(items)):
            grouped.setdefault(intent, []).append(f"{segment}|{identifier}")
        frames: list[str] = []
        for intent, tokens in grouped.items():
            if not tokens:
                continue
            inputtoken = ",".join(tokens)
            if action == "subscribe":
                event = "subscribeIndices" if intent == "index" else "subscribeScrips"
                payload = {"event": event, "inputtoken": inputtoken, "ack_symbol": True}
                if intent == "index":
                    payload["auction"] = False
                frames.append(json.dumps(payload))
                if include_snapshot:
                    snap_event = "snapshotIndices" if intent == "index" else "snapshotScrips"
                    snap_payload = {"event": snap_event, "inputtoken": inputtoken, "ack_symbol": True}
                    if intent == "index":
                        snap_payload["auction"] = False
                    frames.append(json.dumps(snap_payload))
            else:
                event = "unsubscribeIndices" if intent == "index" else "unsubscribeScrips"
                frames.append(json.dumps({"event": event, "inputtoken": inputtoken}))
        return frames

    def _send_subscriptions(self, wsapp) -> None:
        with self._lock:
            items = list(self._subscribed)
        for frame in self._build_control_frames(items, "subscribe", include_snapshot=True):
            wsapp.send(frame)

    def subscribe_items(self, items: Iterable[Tuple[str, str, str]]) -> int:
        """Add subscriptions cleanly; returns count of newly added items. Preserves prior state if send fails."""
        requested = {(str(seg).lower(), str(ident), intent) for seg, ident, intent in items}
        if not requested:
            return 0
        with self._lock:
            new = requested - self._subscribed
            if not new:
                return 0
            ws, ready = self._ws, self._started.is_set()
            if not ready or ws is None:
                self._subscribed.update(new)
                return len(new)
            frames = self._build_control_frames(new, "subscribe", include_snapshot=True)
            for frame in frames:
                ws.send(frame)
            self._subscribed.update(new)
            return len(new)

    def reconcile(self, desired: Iterable[Tuple[str, str, str]]) -> None:
        """Make active subscriptions match desired set; preserve prior state on send failure."""
        wanted = {(str(seg).lower(), str(ident), intent) for seg, ident, intent in desired}
        with self._lock:
            removed = self._subscribed - wanted
            added = wanted - self._subscribed
            ws, ready = self._ws, self._started.is_set()
            if not ready or ws is None:
                self._subscribed = set(wanted)
                for seg, ident, intent in removed:
                    self._remove_cached_locked(seg, ident, intent)
                return
            frames = self._build_control_frames(removed, "unsubscribe", include_snapshot=False)
            frames.extend(self._build_control_frames(added, "subscribe", include_snapshot=True))
            for frame in frames:
                ws.send(frame)
            self._subscribed = set(wanted)
            for seg, ident, intent in removed:
                self._remove_cached_locked(seg, ident, intent)

    def _remove_cached_locked(self, segment: str, identifier: str, intent: str) -> None:
        self._ticks.pop((segment, identifier), None)
        if intent == "index":
            self._ticks.pop((segment, f"idx:{identifier.strip().lower()}"), None)
            compact = _compact_index_key(identifier)
            if compact:
                self._ticks.pop((segment, f"idx_compact:{compact}"), None)

    def desired_subscriptions(self) -> list[Tuple[str, str, str]]:
        with self._lock:
            return sorted(self._subscribed)

    def _lookup_tick_locked(self, segment: str, identifier: str, is_index: bool) -> Optional[KotakStreamTick]:
        seg = str(segment).lower()
        if is_index:
            tick = self._ticks.get((seg, f"idx:{identifier.strip().lower()}"))
            if tick is not None:
                return tick
            compact = _compact_index_key(identifier)
            if compact:
                tick = self._ticks.get((seg, f"idx_compact:{compact}"))
                if tick is not None:
                    return tick
        return self._ticks.get((seg, str(identifier)))

    def has_any_cached(self, items: Iterable[Tuple[str, str, str]]) -> bool:
        with self._lock:
            return any(
                self._lookup_tick_locked(seg, ident, is_index=(intent == "index")) is not None
                for seg, ident, intent in items
            )

    def wait_for_items(
        self,
        items: Iterable[Tuple[str, str, str]],
        max_age_seconds: float,
        timeout: float = 1.5,
    ) -> None:
        """Briefly wait for newly subscribed ticks on an active stream."""
        targets = [(str(seg).lower(), str(ident), intent == "index") for seg, ident, intent in items]
        if not targets or timeout <= 0:
            return
        deadline = time.monotonic() + timeout
        while self._started.is_set() and not self._stopped.is_set():
            with self._lock:
                all_ready = all(
                    (tick := self._lookup_tick_locked(seg, ident, is_idx)) is not None
                    and (time.time() - tick.received_at <= max_age_seconds)
                    for seg, ident, is_idx in targets
                )
            if all_ready:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._tick_event.clear()
            with self._lock:
                all_ready = all(
                    (tick := self._lookup_tick_locked(seg, ident, is_idx)) is not None
                    and (time.time() - tick.received_at <= max_age_seconds)
                    for seg, ident, is_idx in targets
                )
            if all_ready:
                return
            self._tick_event.wait(min(0.2, remaining))

    def snapshot(
        self,
        segment: str,
        identifier: str,
        max_age_seconds: float = 10.0,
        is_index: bool = False,
    ) -> Optional[KotakStreamTick]:
        with self._lock:
            tick = self._lookup_tick_locked(segment, identifier, is_index=is_index)
        if tick is None or time.time() - tick.received_at > max_age_seconds:
            return None
        return tick

    def status(self) -> dict:
        with self._lock:
            return {
                "started": bool(self._thread and self._thread.is_alive()),
                "connected": self._started.is_set(),
                "connected_once": self._connected_once,
                "subscribed_instruments": len(self._subscribed),
                "cached_ticks": len(self._ticks),
                "last_message_age_seconds": (
                    round(time.time() - self._last_message_at, 3) if self._last_message_at else None
                ),
                "last_error": self._last_error,
            }

    def close(self) -> None:
        self._stopped.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                logger.exception("Error closing Kotak Neo SFeed WebSocket")
        self._started.clear()
