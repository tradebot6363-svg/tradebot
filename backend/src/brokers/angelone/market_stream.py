"""
Angel One SmartAPI WebSocket V2 market-data stream.

Uses the official SmartApi SDK decoder. The SDK runs in a dedicated daemon thread;
callbacks only update a thread-safe latest-tick cache. Strategy code consumes snapshots
through the adapter's async interface. No orders are sent from this module.
"""
from __future__ import annotations

import logging
import struct
import json
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Iterable, Optional

logger = logging.getLogger("TradeBot.AngelOneStream")

# SmartAPI exchange type IDs documented by Angel One.
_EXCHANGE_TYPE = {"NSE": 1, "NFO": 2, "BSE": 3, "BFO": 4, "MCX": 5}


@dataclass(frozen=True)
class StreamTick:
    token: str
    exchange_type: int
    ltp: Decimal
    open_price: Optional[Decimal]
    bid: Optional[Decimal]
    ask: Optional[Decimal]
    bid_qty: Optional[int]
    ask_qty: Optional[int]
    received_at: float
    exchange_timestamp_ms: Optional[int]


class AngelOneMarketStream:
    def __init__(self, jwt: str, api_key: str, client_code: str, feed_token: str):
        self.jwt, self.api_key = jwt, api_key
        self.client_code, self.feed_token = client_code, feed_token
        self._lock = threading.RLock()
        self._ws = None
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._stopped = threading.Event()
        self._subscribed: set[tuple[int, str]] = set()
        self._ticks: Dict[tuple[int, str], StreamTick] = {}
        self._last_error: Optional[str] = None
        self._last_message_at: Optional[float] = None

    @staticmethod
    def exchange_type(exchange: str) -> int:
        try:
            return _EXCHANGE_TYPE[exchange.upper()]
        except KeyError as exc:
            raise ValueError(f"Unsupported Angel One WebSocket exchange: {exchange}") from exc

    @staticmethod
    def _price(raw) -> Optional[Decimal]:
        if raw in (None, "", 0, "0"):
            return None
        # SmartAPI binary feed prices are paise-scaled integer values.
        return Decimal(str(raw)) / Decimal("100")

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if not all((self.jwt, self.api_key, self.client_code, self.feed_token)):
                raise RuntimeError("Angel One WebSocket credentials are incomplete")
            self._stopped.clear()
            self._started.clear()
            self._thread = threading.Thread(target=self._run, name="angelone-market-stream", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        """Reconnect with certificate verification enabled; never use SDK's CERT_NONE transport."""
        delay = 1.0
        while not self._stopped.is_set():
            try:
                import websocket
                headers = [
                    f"Authorization: {self.jwt}",
                    f"x-api-key: {self.api_key}",
                    f"x-client-code: {self.client_code}",
                    f"x-feed-token: {self.feed_token}",
                ]

                def on_open(wsapp):
                    self._started.set()
                    self._last_error = None
                    self._send_subscriptions(wsapp)
                    def heartbeat():
                        while self._started.is_set() and not self._stopped.wait(25):
                            try:
                                wsapp.send("ping")
                            except Exception:
                                self._started.clear()
                                break
                    threading.Thread(target=heartbeat, name="angelone-heartbeat", daemon=True).start()

                def on_message(wsapp, message):
                    if isinstance(message, (bytes, bytearray)):
                        self._decode_tick(bytes(message))

                def on_error(_wsapp, error):
                    self._last_error = str(error)[:300]
                    self._started.clear()
                    logger.error("Angel One market stream error: %s", self._last_error)

                def on_close(_wsapp, code, reason):
                    self._started.clear()
                    logger.warning("Angel One market stream closed: %s %s", code, reason)

                app = websocket.WebSocketApp(
                    "wss://smartapisocket.angelone.in/smart-stream",
                    header=headers, on_open=on_open, on_message=on_message,
                    on_error=on_error, on_close=on_close,
                )
                self._ws = app
                # Default TLS context verifies the server certificate.
                app.run_forever(ping_interval=15, ping_timeout=8)
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("Angel One WebSocket worker failed")
            finally:
                self._started.clear()
            if not self._stopped.is_set():
                self._stopped.wait(delay)
                delay = min(delay * 2, 30.0)

    @staticmethod
    def _i64(buf: bytes, offset: int) -> int:
        return struct.unpack_from("<q", buf, offset)[0]

    @staticmethod
    def _token(buf: bytes) -> str:
        return buf[:25].split(b"\x00", 1)[0].decode("ascii", errors="strict")

    def _decode_tick(self, packet: bytes) -> None:
        # SmartAPI WebSocket V2 QUOTE payload (mode=2); prices are paise-scaled.
        if len(packet) < 123:
            return
        mode, exchange_type = packet[0], packet[1]
        if mode not in (2, 3):
            return
        token = self._token(packet[2:27])
        ltp = self._price(self._i64(packet, 43))
        if not token or ltp is None or ltp <= 0:
            return
        # QUOTE/SNAP_QUOTE best-five begins at byte 147, 20 bytes per level.
        buys, sells = [], []
        if len(packet) >= 347:
            for idx in range(10):
                off = 147 + idx * 20
                flag = struct.unpack_from("<H", packet, off)[0]
                qty = self._i64(packet, off + 2)
                px = self._i64(packet, off + 10)
                item = {"quantity": qty, "price": px}
                (buys if flag == 0 else sells).append(item)
        bid = self._price(buys[0]["price"]) if buys else None
        ask = self._price(sells[0]["price"]) if sells else None
        tick = StreamTick(
            token=token, exchange_type=exchange_type, ltp=ltp,
            open_price=self._price(self._i64(packet, 91)),
            bid=bid, ask=ask,
            bid_qty=int(buys[0]["quantity"]) if buys else None,
            ask_qty=int(sells[0]["quantity"]) if sells else None,
            received_at=time.time(),
            exchange_timestamp_ms=self._i64(packet, 35) or None,
        )
        with self._lock:
            self._ticks[(exchange_type, token)] = tick
            self._last_message_at = tick.received_at

    @staticmethod
    def _mode_for_exchange(exchange_type: int) -> int:
        # Use SNAP_QUOTE (mode=3) for derivative exchanges (NFO, BFO, MCX) so best-5 bid/ask
        # depth is included; use QUOTE (mode=2) for spot indices (NSE, BSE).
        return 3 if exchange_type in (2, 4, 5) else 2

    def _send_subscriptions(self, wsapp) -> None:
        with self._lock:
            grouped: Dict[tuple[int, int], list[str]] = {}
            for exchange_type, token in self._subscribed:
                mode = self._mode_for_exchange(exchange_type)
                grouped.setdefault((mode, exchange_type), []).append(token)
        if grouped:
            by_mode: Dict[int, Dict[int, list[str]]] = {}
            for (mode, ex), tokens in grouped.items():
                by_mode.setdefault(mode, {})[ex] = tokens
            for mode, ex_map in by_mode.items():
                wsapp.send(json.dumps({
                    "correlationID": "tradebot01", "action": 1,
                    "params": {"mode": mode, "tokenList": [
                        {"exchangeType": ex, "tokens": sorted(set(tokens))}
                        for ex, tokens in ex_map.items()
                    ]},
                }))

    def subscribe(self, exchange: str, tokens: Iterable[str]) -> None:
        """Add subscriptions without poisoning local state when socket.send fails."""
        exchange_type = self.exchange_type(exchange)
        mode = self._mode_for_exchange(exchange_type)
        requested = {str(token) for token in tokens}
        if not requested:
            return
        with self._lock:
            new = requested - {token for ex_type, token in self._subscribed if ex_type == exchange_type}
            ws, ready = self._ws, self._started.is_set()
            if not ready:
                self._subscribed.update((exchange_type, token) for token in new)
                return  # on_open sends the complete desired set
            if new:
                try:
                    ws.send(json.dumps({
                        "correlationID": "tradebot01", "action": 1,
                        "params": {"mode": mode, "tokenList": [{"exchangeType": exchange_type, "tokens": sorted(new)}]},
                    }))
                except Exception:
                    # Keep the tokens absent so the next get_quotes call retries them.
                    logger.exception("Angel One subscription send failed; will retry")
                    raise
                self._subscribed.update((exchange_type, token) for token in new)

    def reconcile(self, desired: Iterable[tuple[str, str]]) -> None:
        """Make active subscriptions match desired pairs; retain retryability on send failure."""
        wanted = {(self.exchange_type(ex), str(token)) for ex, token in desired}
        with self._lock:
            removed = self._subscribed - wanted
            added = wanted - self._subscribed
            ws, ready = self._ws, self._started.is_set()
            if not ready:
                self._subscribed = set(wanted)
                for key in removed:
                    self._ticks.pop(key, None)
                return  # reconnect's on_open sends the full desired set
            # Serialize socket writes and only commit local state after all sends succeed.
            try:
                by_mode: Dict[int, Dict[int, list[str]]] = {}
                for ex_type, token in removed:
                    mode = self._mode_for_exchange(ex_type)
                    by_mode.setdefault(mode, {}).setdefault(ex_type, []).append(token)
                for mode, ex_map in by_mode.items():
                    ws.send(json.dumps({"correlationID": "tradebot01", "action": 0, "params": {"mode": mode, "tokenList": [{"exchangeType": ex, "tokens": sorted(set(tokens))} for ex, tokens in ex_map.items()]}}))
                by_mode = {}
                for ex_type, token in added:
                    mode = self._mode_for_exchange(ex_type)
                    by_mode.setdefault(mode, {}).setdefault(ex_type, []).append(token)
                for mode, ex_map in by_mode.items():
                    ws.send(json.dumps({"correlationID": "tradebot01", "action": 1, "params": {"mode": mode, "tokenList": [{"exchangeType": ex, "tokens": sorted(set(tokens))} for ex, tokens in ex_map.items()]}}))
            except Exception:
                logger.exception("Angel One subscription reconciliation send failed; retaining prior local state for retry")
                raise
            self._subscribed = set(wanted)
            for key in removed:
                self._ticks.pop(key, None)

    def snapshot(self, exchange: str, token: str, max_age_seconds: float = 3.0) -> Optional[StreamTick]:
        key = (self.exchange_type(exchange), str(token))
        with self._lock:
            tick = self._ticks.get(key)
        if tick is None or time.time() - tick.received_at > max_age_seconds:
            return None
        return tick

    def status(self) -> dict:
        with self._lock:
            return {
                "started": bool(self._thread and self._thread.is_alive()),
                "connected": self._started.is_set(),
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
        if ws:
            try:
                ws.close()
            except Exception:
                logger.exception("Error closing Angel One WebSocket")
        self._started.clear()
