import struct
from decimal import Decimal

from src.brokers.angelone.market_stream import AngelOneMarketStream


def _packet():
    p = bytearray(347)
    p[0] = 2  # QUOTE mode
    p[1] = 2  # NFO
    token = b"12345"
    p[2:2 + len(token)] = token
    struct.pack_into("<q", p, 27, 7)
    struct.pack_into("<q", p, 35, 1700000000000)
    struct.pack_into("<q", p, 43, 123450)  # Rs 1234.50
    struct.pack_into("<q", p, 91, 110000)  # Rs 1100.00
    # One buy level, flag 0, qty 10, price Rs 1234.00 (paise scaled)
    struct.pack_into("<H", p, 147, 0)
    struct.pack_into("<q", p, 149, 10)
    struct.pack_into("<q", p, 157, 123400)
    # One sell level, flag 1, qty 12, price Rs 1235.00
    struct.pack_into("<H", p, 167, 1)
    struct.pack_into("<q", p, 169, 12)
    struct.pack_into("<q", p, 177, 123500)
    return bytes(p)


def test_quote_packet_decodes_prices_and_top_of_book():
    stream = AngelOneMarketStream("jwt", "key", "client", "feed")
    stream._decode_tick(_packet())
    tick = stream.snapshot("NFO", "12345", 10)
    assert tick is not None
    assert tick.ltp == Decimal("1234.5")
    assert tick.open_price == Decimal("1100")
    assert tick.bid == Decimal("1234")
    assert tick.ask == Decimal("1235")
    assert tick.bid_qty == 10
    assert tick.ask_qty == 12


def test_stale_or_missing_tick_is_not_returned():
    stream = AngelOneMarketStream("jwt", "key", "client", "feed")
    assert stream.snapshot("NFO", "missing", 3) is None


def test_reconcile_removes_stale_tokens_and_keeps_shared_tokens():
    stream = AngelOneMarketStream("jwt", "key", "client", "feed")
    stream.subscribe("NFO", ["111", "222", "12345"])
    stream._decode_tick(_packet())
    stream.reconcile([("NFO", "222"), ("NSE", "999")])
    assert stream._subscribed == {(2, "222"), (1, "999")}
    assert stream.snapshot("NFO", "12345", 10) is None
    assert stream.status()["subscribed_instruments"] == 2


def test_failed_subscription_send_does_not_poison_retry_state():
    class FailingSocket:
        def send(self, _payload):
            raise OSError("socket is closed")

    stream = AngelOneMarketStream("jwt", "key", "client", "feed")
    stream._ws = FailingSocket()
    stream._started.set()
    try:
        stream.subscribe("NFO", ["777"])
        assert False, "expected socket send failure"
    except OSError:
        pass
    assert (2, "777") not in stream._subscribed


def test_failed_reconcile_preserves_old_desired_set_for_retry():
    class FailingSocket:
        def send(self, _payload):
            raise OSError("socket is closed")

    stream = AngelOneMarketStream("jwt", "key", "client", "feed")
    stream._subscribed = {(2, "111")}
    stream._ws = FailingSocket()
    stream._started.set()
    try:
        stream.reconcile([("NFO", "222")])
        assert False, "expected socket send failure"
    except OSError:
        pass
    assert stream._subscribed == {(2, "111")}
