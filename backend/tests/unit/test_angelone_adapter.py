"""
tests/unit/test_angelone_adapter.py
Unit tests for Angel One SmartAPI adapter and TOTP authenticator.
"""
from decimal import Decimal
from src.brokers.angelone.auth import AngelOneAuthenticator
from src.brokers.angelone.adapter import AngelOneBrokerAdapter
from src.brokers.models import (
    BrokerOrderRequest, BrokerOrderSide, BrokerOrderType, BrokerOrderStatus
)

def test_angelone_totp_generation():
    test_secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    auth = AngelOneAuthenticator(
        api_key="test_api_key",
        client_id="A123456",
        password="test_password",
        totp_secret=test_secret
    )
    totp = auth.generate_totp()
    assert len(totp) == 6
    assert totp.isdigit()

def test_angelone_order_type_mappings():
    adapter = AngelOneBrokerAdapter(
        api_key="test_key",
        client_id="A123456",
        password="test_pass",
        totp_secret="JBSWY3DPEHPK3PXP"
    )

    assert adapter.ORDER_TYPE_MAP[BrokerOrderType.MARKET] == "MARKET"
    assert adapter.ORDER_TYPE_MAP[BrokerOrderType.LIMIT] == "LIMIT"
    assert adapter.ORDER_TYPE_MAP[BrokerOrderType.SL_LIMIT] == "STOPLOSS_LIMIT"
    assert adapter.ORDER_TYPE_MAP[BrokerOrderType.SL_MARKET] == "STOPLOSS_MARKET"

    assert adapter.SIDE_MAP[BrokerOrderSide.BUY] == "BUY"
    assert adapter.SIDE_MAP[BrokerOrderSide.SELL] == "SELL"

    assert adapter.VARIETY_MAP[BrokerOrderType.LIMIT] == "NORMAL"
    assert adapter.VARIETY_MAP[BrokerOrderType.SL_LIMIT] == "STOPLOSS"

def test_angelone_place_order_validation():
    adapter = AngelOneBrokerAdapter(
        api_key="test_key",
        client_id="A123456",
        password="test_pass",
        totp_secret="JBSWY3DPEHPK3PXP"
    )

    req = BrokerOrderRequest(
        tradingsymbol="NIFTY26NOV25400CE",
        exchange="NFO",
        transaction_type=BrokerOrderSide.BUY,
        quantity=50,
        order_type=BrokerOrderType.LIMIT,
        price=Decimal("120.00")
    )

    coro = adapter.place_order(req)
    try:
        coro.send(None)
    except StopIteration as e:
        res = e.value
        assert res.status == BrokerOrderStatus.REJECTED
        assert "not initialised" in res.message.lower()


def test_broker_test_connection_waits_for_first_tick_and_closes_stream(monkeypatch):
    from src.api.routes import broker as broker_routes
    from src.brokers.models import Quote
    from config.settings import global_settings

    closed = {"count": 0}
    calls = {"quotes": 0}

    class FakeStream:
        def close(self):
            closed["count"] += 1

    class FakeAdapter:
        def __init__(self, **_kw):
            self._market_stream = FakeStream()

        async def authenticate(self):
            return True

        async def get_quotes(self, instruments):
            calls["quotes"] += 1
            if calls["quotes"] < 3:
                return {}
            inst = list(instruments)[0]
            return {inst.tradingsymbol: Quote(symbol=inst.tradingsymbol, ltp=Decimal("25123.45"))}

    monkeypatch.setattr(global_settings, "BROKER_TYPE", "ANGELONE")
    monkeypatch.setattr(global_settings, "ANGELONE_API_KEY", "k")
    monkeypatch.setattr(global_settings, "ANGELONE_CLIENT_ID", "c")
    monkeypatch.setattr(global_settings, "ANGELONE_PASSWORD", "p")
    monkeypatch.setattr(global_settings, "ANGELONE_TOTP_SECRET", "JBSWY3DPEHPK3PXP")
    monkeypatch.setattr("src.brokers.angelone.adapter.AngelOneBrokerAdapter", FakeAdapter)

    async def fast_sleep(_delay):
        return None

    monkeypatch.setattr(broker_routes.asyncio, "sleep", fast_sleep)

    coro = broker_routes.test_connection()
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        result = exc.value
    assert result["status"] == "CONNECTED"
    assert result["ltp"] == "25123.45"
    assert calls["quotes"] == 3
    assert closed["count"] == 1
