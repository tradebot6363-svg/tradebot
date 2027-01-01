"""Unit tests for Kotak Neo SFeed native_batch WebSocket stream and adapter wiring."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import struct

import httpx

from config.settings import AppSettings, global_settings
from src.brokers.kotakneo.adapter import KotakNeoBrokerAdapter
from src.brokers.kotakneo.auth import KotakNeoAuthenticator, resolve_sfeed_url
from src.brokers.kotakneo.market_stream import (
    DEFAULT_DIVIDER,
    HEADER_SIZE,
    KotakNeoMarketStream,
    LEVEL_MINI_TOUCH_LINE,
    LEVEL_TOUCH_LINE,
    MSG_INDEX,
    MSG_MARKET_PICTURE,
    decode_packet,
    split_batch,
)
from src.brokers.kotakneo.quote_diagnostics import QuoteDiagnostics
from src.brokers.models import InstrumentInfo
from src.data.index_spot import spot_instrument
from src.main import create_broker_adapter, engine_poll_interval


def _scrip_packet(
    *,
    exchange_id: int = 2,
    level: int = LEVEL_TOUCH_LINE,
    token: int = 55551,
    ltt: int = 1757915078,
    lut: int = 1757915079,
    open_px: int = 12515,
    ltp: int = 18535,
    bid_px: int = 18500,
    bid_qty: int = 300,
    ask_px: int = 18550,
    ask_qty: int = 450,
) -> bytes:
    body = struct.pack(
        "<IqqqqqIIIIIqIIIIhiIdiIIIIIBI",
        token,
        1000,
        1200,
        50000,
        ltt,
        lut,
        open_px,
        12000,
        19000,
        11800,
        ltp,
        65,
        14500,
        0,
        1,
        1,
        1,
        500,
        100000,
        1000000,
        500,
        30000,
        5,
        25000,
        1000,
        65,
        2,
        1,
    )
    depth = struct.pack("<qii", bid_qty, bid_px, 2) + struct.pack("<qii", ask_qty, ask_px, 3)
    total_len = HEADER_SIZE + len(body) + len(depth)
    header = struct.pack("<HHbBBBB", total_len, MSG_MARKET_PICTURE, exchange_id, level, 0, 1, 0)
    return header + body + depth


def _index_packet(
    *,
    exchange_id: int = 1,
    token: int = 26000,
    open_px: int = 2520630,
    index_val: int = 2517340,
    ltt: int = 1757915080,
    name: bytes = b"Nifty 50",
) -> bytes:
    padded_name = name.ljust(21, b"\x00")[:21]
    body = struct.pack(
        "<IiiiiiQiiidBi21s",
        token,
        open_px,
        2521000,
        2525000,
        2515000,
        index_val,
        ltt,
        2627700,
        2120000,
        -13,
        0.0,
        2,
        1,
        padded_name,
    )
    total_len = HEADER_SIZE + len(body)
    header = struct.pack("<HHbBBBB", total_len, MSG_INDEX, exchange_id, 0, 0, 1, 0)
    return header + body


def _mini_packet(*, exchange_id: int = 2, token: int = 55551, ltp: int = 19025, ltt: int = 1757915085) -> bytes:
    body = struct.pack("<IqIqIiiIBI", token, ltt, ltp, 65, 12000, 120, 7025, 65, 2, 1)
    total_len = HEADER_SIZE + len(body)
    header = struct.pack("<HHbBBBB", total_len, MSG_MARKET_PICTURE, exchange_id, LEVEL_MINI_TOUCH_LINE, 0, 1, 0)
    return header + body


def test_sfeed_batch_decode_scrip_index_and_sentinel():
    batch = _index_packet() + _scrip_packet()
    packets = split_batch(batch)
    assert len(packets) == 2

    idx = decode_packet(packets[0], {1: 100, 2: 100}, received_at=100.0)
    assert idx is not None
    assert idx.is_index is True
    assert idx.segment == "nse_cm"
    assert idx.name == "Nifty 50"
    assert idx.ltp == Decimal("25173.4")
    assert idx.open_price == Decimal("25206.3")
    assert idx.observed_at == datetime.fromtimestamp(1757915080, timezone.utc)

    opt = decode_packet(packets[1], {1: 100, 2: 100}, received_at=100.0)
    assert opt is not None
    assert opt.is_index is False
    assert opt.segment == "nse_fo"
    assert opt.token == "55551"
    assert opt.ltp == Decimal("185.35")
    assert opt.open_price == Decimal("125.15")
    assert opt.bid == Decimal("185")
    assert opt.ask == Decimal("185.5")
    assert opt.depth_qty == 750
    assert opt.observed_at == datetime.fromtimestamp(1757915079, timezone.utc)

    # Negative 1900 sentinel timestamp in never-updated option normalizes to None (unknown).
    never_updated = decode_packet(_scrip_packet(ltt=0, lut=-2209008600, open_px=0), {}, received_at=100.0)
    assert never_updated is not None
    assert never_updated.observed_at is None
    assert never_updated.open_price is None


def test_sfeed_lite_preserves_open_and_ignores_truncated_tail():
    stream = KotakNeoMarketStream("tok", "sid", "UCC1")
    stream._dividers = {1: DEFAULT_DIVIDER, 2: DEFAULT_DIVIDER}
    stream._handle_binary_frame(_scrip_packet() + b"\x10\x00\x01")
    first = stream.snapshot("nse_fo", "55551", 10.0)
    assert first is not None and first.open_price == Decimal("125.15")

    stream._handle_binary_frame(_mini_packet())
    lite = stream.snapshot("nse_fo", "55551", 10.0)
    assert lite is not None
    assert lite.ltp == Decimal("190.25")
    assert lite.open_price == Decimal("125.15")


def test_sfeed_auth_ack_index_lookup_and_reconcile_safety():
    sent: list[dict] = []

    class FakeSocket:
        def __init__(self, fail: bool = False):
            self.fail = fail
            self.closed = False

        def send(self, payload: str):
            if self.fail:
                raise OSError("socket down")
            sent.append(json.loads(payload))

        def close(self):
            self.closed = True

    stream = KotakNeoMarketStream("tok_1", "sid_1", "UCC1", url="https://sfeed.kotak.test/apifeed")
    assert stream.url == "wss://sfeed.kotak.test/apifeed"

    stream.subscribe_items([("nse_cm", "Nifty 50", "index"), ("nse_fo", "55551", "scrips")])
    ws = FakeSocket()
    stream._ws = ws

    auth_frame = stream._build_auth_frame()
    assert auth_frame["user"] == "UCC1"
    assert auth_frame["auth"] == "sid_1"
    assert auth_frame["token"] == "tok_1"
    assert auth_frame["format"] == "native_batch"

    # Simulate server auth acknowledgement (1119) with exchange dividers.
    stream._handle_text_frame(
        ws,
        json.dumps(
            {
                "message_code": 1119,
                "format": "native_batch",
                "exchanges": {"nse_cm": {"value": 1, "divider": 100}, "nse_fo": {"value": 2, "divider": 100}},
            }
        ),
    )
    assert stream.status()["connected"] is True
    assert any(f["event"] == "subscribeIndices" and f.get("auction") is False for f in sent)
    assert any(f["event"] == "snapshotIndices" and f.get("auction") is False for f in sent)
    assert any(f["event"] == "subscribeScrips" and f["inputtoken"] == "nse_fo|55551" for f in sent)

    # Index packet uses Kotak's internal numeric token 26000, not Angel's 99926000.
    stream._handle_text_frame(ws, json.dumps({"message_code": 1109, "trading_symbols": {"nse_cm|26000": "NIFTY 50"}}))
    stream._handle_binary_frame(_index_packet(token=26000, name=b"NIFTY 50"))
    spot_tick = stream.snapshot("nse_cm", "Nifty 50", 10.0, is_index=True)
    assert spot_tick is not None
    assert spot_tick.ltp == Decimal("25173.4")

    # Failed send preserves subscription state for retry.
    stream._ws = FakeSocket(fail=True)
    try:
        stream.subscribe_items([("nse_fo", "55552", "scrips")])
        assert False, "expected send error"
    except OSError:
        pass
    assert ("nse_fo", "55552", "scrips") not in stream._subscribed

    stream._ws = ws
    sent.clear()
    stream.reconcile([("nse_cm", "Nifty 50", "index"), ("nse_fo", "55552", "scrips")])
    assert any(f["event"] == "unsubscribeScrips" and f["inputtoken"] == "nse_fo|55551" for f in sent)
    assert any(f["event"] == "subscribeScrips" and f["inputtoken"] == "nse_fo|55552" for f in sent)
    assert stream.snapshot("nse_fo", "55551", 10.0) is None

    # native_fallback closes socket and clears ready flag.
    stream._handle_text_frame(ws, json.dumps({"message_code": 1119, "format": "native_fallback"}))
    assert ws.closed is True
    assert stream.status()["connected"] is False
    assert stream.status()["connected_once"] is True


def test_disconnect_after_connect_does_not_block_get_quotes():
    adapter = KotakNeoBrokerAdapter("k", "UCC1", "9876543210", "123456", "JBSWY3DPEHPK3PXP")
    stream = KotakNeoMarketStream("tok", "sid", "UCC1")
    stream._connected_once = True
    stream._started.clear()
    stream.start = lambda: None
    called = {"wait": 0}

    def fail_if_waited(_timeout=None):
        called["wait"] += 1
        return False

    stream._started.wait = fail_if_waited
    adapter._market_stream = stream
    spot = spot_instrument("NIFTY", "kotakneo")

    quotes = asyncio.run(adapter.get_quotes([spot]))
    assert quotes == {}
    assert called["wait"] == 0


def test_wait_for_items_wakes_on_first_tick_and_compact_index_match():
    import threading

    stream = KotakNeoMarketStream("tok", "sid", "UCC1")
    stream._dividers = {1: 100}
    stream._started.set()

    def push_soon():
        threading.Event().wait(0.05)
        stream._handle_binary_frame(_index_packet(token=26000, name=b"NIFTY50"))

    threading.Thread(target=push_soon, daemon=True).start()
    stream.wait_for_items([("nse_cm", "Nifty 50", "index")], 10.0, timeout=1.5)
    tick = stream.snapshot("nse_cm", "Nifty 50", 10.0, is_index=True)
    assert tick is not None
    assert tick.ltp == Decimal("25173.4")


async def test_load_journal_from_db_hydrates_startup_logs(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from src.api.routes import monitor
    from src.core.clock import IST
    from src.storage.models import Base, EventLog
    from src.storage.repository import EventLogger

    db_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'journal.db'}")
    async with db_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(db_engine, expire_on_commit=False)

    orig_journal = list(monitor.state_cache["event_journal"])
    try:
        async with Session() as s:
            s.add(EventLog(
                timestamp=datetime(2027, 1, 1, 3, 45, 6),  # naive UTC -> 09:15:06 IST
                level="INFO", category="EXECUTION", event_name="ORDER_FILLED", details="entry fill",
            ))
            await s.commit()
            await EventLogger.log_event(
                s, "INFO", "EXECUTION", "STOP_LOSS_HIT", "sl exit",
                timestamp=datetime(2027, 1, 1, 9, 15, 28, tzinfo=IST),
            )

        monitor.state_cache["event_journal"] = []
        count = await monitor.load_journal_from_db(session_factory=Session, limit=200)
        assert count == 2
        assert [e["event_name"] for e in monitor.state_cache["event_journal"]] == [
            "STOP_LOSS_HIT",
            "ORDER_FILLED",
        ]
        assert monitor.state_cache["event_journal"][0]["timestamp"] == "2027-01-01 09:15:28"
        assert monitor.state_cache["event_journal"][1]["timestamp"] == "2027-01-01 09:15:06"
    finally:
        monitor.state_cache["event_journal"] = orig_journal
        await db_engine.dispose()


def test_dynamic_url_resolution_and_kotak_adapter_stream_quotes(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path.endswith("/login/1.0/tradeApiLogin"):
            return httpx.Response(200, json={"data": {"token": "vt", "sid": "vs"}})
        if request.url.path.endswith("/login/1.0/tradeApiValidate"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "token": "tok_live",
                        "sid": "sid_live",
                        "ucc": "UCC_LIVE",
                        "baseUrl": "https://e21.kotaksecurities.com",
                        "dataCenter": "E21",
                        "feedUrl": "https://fallback-feed.kotak.test/apifeed",
                        "rtUrl": "https://e21.kotaksecurities.com/realtime",
                    }
                },
            )
        if "lapi.kotaksecurities.com/5config/config" in url:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "configs": {
                            "E21_broadcast_source": "ks",
                            "E21_ks_broadcast_endpoint": "https://sfeed-e21.kotak.test/apifeed",
                            "E21_ks_interactive_endpoint": "https://e21.kotaksecurities.com/realtime",
                        }
                    }
                },
            )
        return httpx.Response(404)

    async def scenario():
        auth = KotakNeoAuthenticator("k", "UCC_LIVE", "9876543210", "123456", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sess = await auth.create_session(client=client)
        assert resolve_sfeed_url(sess) == "wss://sfeed-e21.kotak.test/apifeed"

        adapter = KotakNeoBrokerAdapter("k", "UCC_LIVE", "9876543210", "123456", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        diag = QuoteDiagnostics("NIFTY2710525250PE,NIFTY2710525250CE", 120, tmp_path)
        adapter.quote_diagnostics = diag
        try:
            assert await adapter.authenticate() is True
            assert adapter._market_stream is not None
            assert adapter._market_stream.url == "wss://sfeed-e21.kotak.test/apifeed"

            # Stub running stream state without opening external network sockets.
            adapter._market_stream.start = lambda: None
            adapter._market_stream._ws = type("WS", (), {"send": lambda self, _: None, "close": lambda self: None})()
            adapter._market_stream._dividers = {1: 100, 2: 100}
            adapter._market_stream._started.set()
            adapter._symbol_token_map["NIFTY2710525250PE"] = "55551"

            spot = spot_instrument("NIFTY", "kotakneo")
            pe = InstrumentInfo(
                instrument_token=55551,
                exchange_token=55551,
                tradingsymbol="NIFTY2710525250PE",
                name="NIFTY",
                last_price=Decimal("0"),
                expiry=datetime(2027, 1, 5),
                strike=Decimal("25250"),
                tick_size=Decimal("0.05"),
                lot_size=65,
                instrument_type="PE",
                segment="nse_fo",
                exchange="NFO",
            )
            await adapter.reconcile_market_data([spot, pe])
            adapter._market_stream._handle_binary_frame(_index_packet() + _scrip_packet())

            quotes = await adapter.get_quotes([spot, pe])
            assert quotes["Nifty 50"].ltp == Decimal("25173.4")
            assert quotes["NIFTY2710525250PE"].ltp == Decimal("185.35")
            assert quotes["NIFTY2710525250PE"].bid == Decimal("185")
            assert quotes["NIFTY2710525250PE"].ask == Decimal("185.5")
            assert quotes["NIFTY2710525250PE"].depth_qty == 750

            paper = create_broker_adapter(AppSettings(BROKER_TYPE="KOTAKNEO", TRADE_MODE="PAPER"))
            assert hasattr(paper, "market_stream_status")
            assert engine_poll_interval(AppSettings(BROKER_TYPE="KOTAKNEO", KOTAKNEO_WEBSOCKET_ENABLED=True)) == 0.25
            assert engine_poll_interval(AppSettings(BROKER_TYPE="KOTAKNEO", KOTAKNEO_WEBSOCKET_ENABLED=False)) == 1.0
            assert engine_poll_interval(AppSettings(BROKER_TYPE="ANGELONE")) == 0.25
            assert engine_poll_interval(AppSettings(BROKER_TYPE="KITE")) == 1.0
        finally:
            diag.close()
            await adapter.logout()
        assert adapter._market_stream is None

    asyncio.run(scenario())


def test_kotakneo_test_connection_falls_back_to_rest_after_hours(monkeypatch):
    from src.api.routes import broker as broker_routes
    from src.brokers.models import Quote

    orig = (
        global_settings.BROKER_TYPE,
        global_settings.KOTAKNEO_API_KEY,
        global_settings.KOTAKNEO_UCC,
        global_settings.KOTAKNEO_MOBILE_NUMBER,
        global_settings.KOTAKNEO_MPIN,
        global_settings.KOTAKNEO_TOTP_SECRET,
        global_settings.KOTAKNEO_WEBSOCKET_ENABLED,
    )
    global_settings.BROKER_TYPE = "KOTAKNEO"
    global_settings.KOTAKNEO_API_KEY = "k"
    global_settings.KOTAKNEO_UCC = "UCC1"
    global_settings.KOTAKNEO_MOBILE_NUMBER = "+919876543210"
    global_settings.KOTAKNEO_MPIN = "123456"
    global_settings.KOTAKNEO_TOTP_SECRET = "JBSWY3DPEHPK3PXP"
    global_settings.KOTAKNEO_WEBSOCKET_ENABLED = True

    calls = {"ws": 0, "rest": 0, "closed": 0}

    class FakeStream:
        def close(self):
            calls["closed"] += 1

    class FakeKotak:
        def __init__(self, **_kwargs):
            self._client = None
            self._market_stream = FakeStream()

        async def authenticate(self):
            return True

        async def get_quotes(self, _insts):
            calls["ws"] += 1
            return {}  # simulate after-hours quiet WebSocket

        async def get_rest_quotes(self, insts):
            calls["rest"] += 1
            s = list(insts)[0]
            return {s.tradingsymbol: Quote(symbol=s.tradingsymbol, ltp=Decimal("25206.30"))}

    async def fast_sleep(_delay):
        return None

    monkeypatch.setattr("src.brokers.kotakneo.adapter.KotakNeoBrokerAdapter", FakeKotak)
    monkeypatch.setattr(broker_routes.asyncio, "sleep", fast_sleep)
    try:
        res = asyncio.run(broker_routes.test_connection())
        assert res["status"] == "CONNECTED"
        assert res["ltp"] == "25206.30"
        assert calls["ws"] == 12
        assert calls["rest"] == 1
        assert calls["closed"] == 1
    finally:
        (
            global_settings.BROKER_TYPE,
            global_settings.KOTAKNEO_API_KEY,
            global_settings.KOTAKNEO_UCC,
            global_settings.KOTAKNEO_MOBILE_NUMBER,
            global_settings.KOTAKNEO_MPIN,
            global_settings.KOTAKNEO_TOTP_SECRET,
            global_settings.KOTAKNEO_WEBSOCKET_ENABLED,
        ) = orig
