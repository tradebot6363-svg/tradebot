"""Unit tests for Kotak Neo Trade API v2 authenticator, adapter, wiring, and diagnostics."""
import asyncio
from datetime import datetime
from decimal import Decimal
import json
from urllib.parse import parse_qs

import httpx
import pytest

from config.settings import AppSettings, LIVE_CONFIRMATION_PHRASE, global_settings
from src.brokers.kotakneo.adapter import KotakNeoBrokerAdapter, _parse_expiry, _parse_strike
from src.brokers.kotakneo.auth import KotakNeoAuthenticator
from src.brokers.mock.paper_broker import PaperBrokerAdapter
from src.brokers.models import (
    BrokerOrderRequest,
    BrokerOrderSide,
    BrokerOrderStatus,
    BrokerOrderType,
)
from src.data.index_spot import spot_instrument
from src.main import create_broker_adapter


def test_kotakneo_totp_and_two_step_auth(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), dict(request.headers), request.content.decode()))
        if request.url.path.endswith("/login/1.0/tradeApiLogin"):
            assert request.headers["authorization"] == "my_api_key"
            assert request.headers["neo-fin-key"] == "neotradeapi"
            body = json.loads(request.content.decode())
            assert body["mobileNumber"] == "+919876543210"
            assert body["ucc"] == "UCC001"
            assert len(body["totp"]) == 6
            return httpx.Response(200, json={"data": {"token": "view_tok", "sid": "view_sid"}})
        if request.url.path.endswith("/login/1.0/tradeApiValidate"):
            assert request.headers["sid"] == "view_sid"
            assert request.headers["auth"] == "view_tok"
            body = json.loads(request.content.decode())
            assert body["mpin"] == "123456"
            return httpx.Response(
                200,
                json={"data": {"token": "trade_tok", "sid": "trade_sid", "greetingName": "KAVIN KUMAR", "baseUrl": "https://gw-napi.kotaksecurities.com/"}},
            )
        raise AssertionError(f"Unexpected URL {request.url}")

    transport = httpx.MockTransport(handler)
    auth = KotakNeoAuthenticator(
        api_key="my_api_key",
        ucc="UCC001",
        mobile_number="9876543210",
        mpin="123456",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
    )

    async def scenario():
        async with httpx.AsyncClient(transport=transport) as client:
            return await auth.create_session(client=client)

    sess = asyncio.run(scenario())
    assert sess.session_token == "trade_tok"
    assert sess.session_sid == "trade_sid"
    assert sess.base_url == "https://gw-napi.kotaksecurities.com"
    assert sess.greeting_name == "KAVIN KUMAR"
    assert len(calls) == 2


def test_kotakneo_expiry_and_strike_parsers():
    # NSE 1980-offset epoch (e.g. 2026-12-10 UTC - 315513000)
    target = datetime(2026, 12, 10)
    epoch_1980 = int(target.timestamp()) - 315513000
    parsed = _parse_expiry("", str(epoch_1980), "NIFTY26DEC25000CE")
    assert parsed is not None
    assert parsed.year == 2026

    assert _parse_strike("2500000", "NIFTY10DEC2625000CE", True) == Decimal("25000")
    assert _parse_strike("25000.0", "NIFTY10DEC2625000PE", True) == Decimal("25000.0")
    assert _parse_strike("0", "NIFTY10DEC26FUT", False) is None


def test_kotakneo_instruments_quotes_orders_and_positions(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.BASE_DIR", tmp_path)
    csv_body = (
        "pSymbol; ,pExchSeg,pInstType,pSymbolName,pTrdSymbol,pOptionType,lLotSize,dTickSize;,lExpiryDate,pExpiryDate,dStrikePrice;\n"
        "55551,nse_fo,OPTIDX,NIFTY,NIFTY10DEC2625000CE,CE,65,5,,10DEC2026,2500000\n"
        "55552,nse_fo,OPTIDX,NIFTY,NIFTY10DEC2625000PE,PE,65,0.05,,10DEC2026,25000\n"
    )
    placed_jdata = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/login/1.0/tradeApiLogin"):
            return httpx.Response(200, json={"data": {"token": "vt", "sid": "vs"}})
        if path.endswith("/login/1.0/tradeApiValidate"):
            return httpx.Response(200, json={"data": {"token": "tok", "sid": "sid", "baseUrl": "https://gw.kotak.test"}})
        if path.endswith("/script-details/1.0/masterscrip/file-paths"):
            return httpx.Response(200, json={"data": {"filesPaths": ["https://cdn.kotak.test/transformed/nse_fo.csv"]}})
        if path.endswith("/transformed/nse_fo.csv"):
            return httpx.Response(200, text=csv_body)
        if "/script-details/1.0/quotes/neosymbol/" in path:
            return httpx.Response(
                200,
                json=[
                    {
                        "exchange": "nse_cm",
                        "exchange_token": "Nifty 50",
                        "display_symbol": "Nifty 50",
                        "lstup_time": "1757915078",
                        "ltp": "25020.50",
                        "ohlc": {"open": "25000.00", "high": "25050.00", "low": "24980.00", "close": "24990.00"},
                        "depth": {"buy": [], "sell": []},
                    },
                    {
                        "exchange": "nse_fo",
                        "exchange_token": "55551",
                        "display_symbol": "NIFTY10DEC2625000CE",
                        "ltp": "125.50",
                        "ohlc": {"open": "115.00"},
                        "depth": {
                            "buy": [{"price": "125.00", "quantity": "300"}],
                            "sell": [{"price": "125.75", "quantity": "450"}],
                        },
                    },
                ],
            )
        if path.endswith("/quick/user/limits"):
            return httpx.Response(200, json={"stat": "Ok", "Net": "250000.00"})
        if path.endswith("/quick/order/rule/ms/place"):
            qs = parse_qs(request.content.decode())
            placed_jdata.append(json.loads(qs["jData"][0]))
            return httpx.Response(200, json={"stat": "Ok", "stCode": 200, "nOrdNo": "KOTAK_ORD_1"})
        if path.endswith("/quick/order/vr/modify"):
            return httpx.Response(200, json={"stat": "Ok", "stCode": 200})
        if path.endswith("/quick/order/cancel"):
            return httpx.Response(200, json={"stat": "Ok", "stCode": 200})
        if path.endswith("/quick/order/history"):
            return httpx.Response(
                200,
                json={"stat": "Ok", "data": [{"nOrdNo": "KOTAK_ORD_1", "ordSt": "complete", "fldQty": 65, "avgPrc": "125.60"}]},
            )
        if path.endswith("/quick/user/orders"):
            return httpx.Response(
                200,
                json={
                    "stat": "Ok",
                    "data": [
                        {
                            "nOrdNo": "KOTAK_ORD_1",
                            "trdSym": "NIFTY10DEC2625000CE",
                            "exSeg": "nse_fo",
                            "trnsTp": "B",
                            "qty": 65,
                            "ordSt": "complete",
                            "fldQty": 65,
                            "avgPrc": "125.60",
                            "tok": "55551",
                        }
                    ],
                },
            )
        if path.endswith("/quick/user/positions"):
            return httpx.Response(
                200,
                json={
                    "stat": "Ok",
                    "data": [
                        {
                            "trdSym": "NIFTY10DEC2625000CE",
                            "exSeg": "nse_fo",
                            "tok": "55551",
                            "cfBuyQty": "0",
                            "flBuyQty": "65",
                            "cfSellQty": "0",
                            "flSellQty": "0",
                            "buyAmt": "8164.00",
                            "sellAmt": "0",
                            "ltp": "140.00",
                            "rpnl": "0",
                        }
                    ],
                },
            )
        if path.endswith("/quick/user/trades"):
            return httpx.Response(
                200,
                json={
                    "stat": "Ok",
                    "data": [
                        {
                            "exOrdId": "EX1",
                            "nOrdNo": "KOTAK_ORD_1",
                            "trdSym": "NIFTY10DEC2625000CE",
                            "exSeg": "nse_fo",
                            "trnsTp": "B",
                            "fldQty": 65,
                            "avgPrc": "125.60",
                            "exTm": "10-Dec-2026 09:16:02",
                            "prod": "MIS",
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected URL {request.url}")

    adapter = KotakNeoBrokerAdapter(
        "k",
        "UCC1",
        "9876543210",
        "123456",
        "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        use_websocket=False,
    )
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def scenario():
        assert await adapter.authenticate() is True
        insts = await adapter.get_instruments("NFO")
        assert [i.tradingsymbol for i in insts] == ["NIFTY10DEC2625000CE", "NIFTY10DEC2625000PE"]
        assert insts[0].strike == Decimal("25000")
        assert insts[0].tick_size == Decimal("0.05")
        assert insts[0].lot_size == 65

        spot = adapter.get_spot_instrument("NIFTY")
        assert spot is not None and spot.tradingsymbol == "Nifty 50"

        quotes = await adapter.get_quotes([spot, insts[0]])
        assert quotes["Nifty 50"].ltp == Decimal("25020.50")
        assert quotes["Nifty 50"].open == Decimal("25000.00")
        assert int(quotes["Nifty 50"].observed_at.timestamp()) == 1757915078
        assert quotes["NIFTY10DEC2625000CE"].bid == Decimal("125.00")
        assert quotes["NIFTY10DEC2625000CE"].ask == Decimal("125.75")
        assert quotes["NIFTY10DEC2625000CE"].depth_qty == 750

        assert await adapter.get_available_margin() == Decimal("250000.00")

        placed = await adapter.place_order(
            BrokerOrderRequest(
                tradingsymbol="NIFTY10DEC2625000CE",
                exchange="NFO",
                transaction_type=BrokerOrderSide.BUY,
                quantity=65,
                order_type=BrokerOrderType.LIMIT,
                price=Decimal("126.00"),
            )
        )
        assert placed.order_id == "KOTAK_ORD_1"
        assert placed.status == BrokerOrderStatus.OPEN
        assert placed_jdata[0]["es"] == "nse_fo"
        assert placed_jdata[0]["ts"] == "NIFTY10DEC2625000CE"

        assert await adapter.modify_order("KOTAK_ORD_1", price=Decimal("127.00")) is True
        st = await adapter.get_order_status("KOTAK_ORD_1")
        assert st.status == BrokerOrderStatus.COMPLETE
        assert st.average_price == Decimal("125.60")
        assert len(await adapter.get_order_book()) == 1
        positions = await adapter.get_positions()
        assert positions[0].quantity == 65
        assert positions[0].average_price == Decimal("125.6")
        trades = await adapter.get_trade_history()
        assert trades[0].broker_name == "KOTAKNEO"
        assert trades[0].fill_price == Decimal("125.60")
        assert await adapter.cancel_order("KOTAK_ORD_1") is True
        await adapter._client.aclose()

    asyncio.run(scenario())


def test_create_broker_adapter_supports_kotakneo_and_preserves_angelone():
    kotak_paper = create_broker_adapter(AppSettings(BROKER_TYPE="KOTAKNEO", TRADE_MODE="PAPER"))
    assert isinstance(kotak_paper, PaperBrokerAdapter)
    assert isinstance(kotak_paper.data_source, KotakNeoBrokerAdapter)

    angel_paper = create_broker_adapter(AppSettings(BROKER_TYPE="ANGELONE", TRADE_MODE="PAPER"))
    assert isinstance(angel_paper, PaperBrokerAdapter)

    with pytest.raises(SystemExit):
        create_broker_adapter(AppSettings(BROKER_TYPE="KOTAKNEO", TRADE_MODE="LIVE"))

    live_kotak = create_broker_adapter(
        AppSettings(
            BROKER_TYPE="KOTAKNEO",
            TRADE_MODE="LIVE",
            CONFIRM_LIVE_TRADING_PHRASE=LIVE_CONFIRMATION_PHRASE,
            KOTAKNEO_API_KEY="api_key",
            KOTAKNEO_UCC="UCC1",
            KOTAKNEO_MOBILE_NUMBER="9876543210",
            KOTAKNEO_MPIN="123456",
            KOTAKNEO_TOTP_SECRET="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        )
    )
    assert isinstance(live_kotak, KotakNeoBrokerAdapter)


def test_kotakneo_broker_route_status_and_test_connection(monkeypatch):
    from src.api.routes import broker as broker_routes
    from src.brokers.models import Quote

    orig = (
        global_settings.BROKER_TYPE,
        global_settings.KOTAKNEO_API_KEY,
        global_settings.KOTAKNEO_UCC,
        global_settings.KOTAKNEO_MOBILE_NUMBER,
        global_settings.KOTAKNEO_MPIN,
        global_settings.KOTAKNEO_TOTP_SECRET,
    )
    global_settings.BROKER_TYPE = "KOTAKNEO"
    global_settings.KOTAKNEO_API_KEY = "k"
    global_settings.KOTAKNEO_UCC = "UCC1"
    global_settings.KOTAKNEO_MOBILE_NUMBER = "+919876543210"
    global_settings.KOTAKNEO_MPIN = "123456"
    global_settings.KOTAKNEO_TOTP_SECRET = "JBSWY3DPEHPK3PXP"

    class FakeKotak:
        def __init__(self, **kwargs):
            self._client = None

        async def authenticate(self):
            return True

        async def get_quotes(self, insts):
            s = spot_instrument("NIFTY", "kotakneo")
            return {s.tradingsymbol: Quote(symbol=s.tradingsymbol, ltp=Decimal("25600.00"))}

    monkeypatch.setattr("src.brokers.kotakneo.adapter.KotakNeoBrokerAdapter", FakeKotak)
    try:
        status = asyncio.run(broker_routes.broker_status())
        assert status["broker"] == "KOTAKNEO"
        assert status["credentials_configured"] is True
        probe = asyncio.run(broker_routes.test_connection())
        assert probe["status"] == "CONNECTED"
        assert probe["broker"] == "KOTAKNEO"
        assert probe["ltp"] == "25600.00"
    finally:
        (
            global_settings.BROKER_TYPE,
            global_settings.KOTAKNEO_API_KEY,
            global_settings.KOTAKNEO_UCC,
            global_settings.KOTAKNEO_MOBILE_NUMBER,
            global_settings.KOTAKNEO_MPIN,
            global_settings.KOTAKNEO_TOTP_SECRET,
        ) = orig


def test_kotakneo_order_history_picks_terminal_row_and_reauths_on_401():
    auth_calls = {"count": 0}
    pos_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/quick/order/history"):
            return httpx.Response(
                200,
                json={
                    "stat": "Ok",
                    "data": [
                        {"nOrdNo": "K1", "ordSt": "open pending", "fldQty": 0, "avgPrc": "0"},
                        {"nOrdNo": "K1", "ordSt": "open", "fldQty": 0, "avgPrc": "0"},
                        {"nOrdNo": "K1", "ordSt": "complete", "fldQty": 65, "avgPrc": "152.10"},
                    ],
                },
            )
        if path.endswith("/quick/user/positions"):
            pos_calls["count"] += 1
            if pos_calls["count"] == 1:
                return httpx.Response(401, json={"stat": "Not_Ok", "emsg": "Session expired"})
            return httpx.Response(200, json={"stat": "Ok", "data": []})
        return httpx.Response(404)

    async def run():
        from src.brokers.kotakneo.auth import KotakNeoSession
        adapter = KotakNeoBrokerAdapter("k", "UCC1", "9876543210", "123456", "JBSWY3DPEHPK3PXP")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        adapter._session = KotakNeoSession("tok1", "sid1", "https://neo.example.com", "k", "UCC1")

        async def fake_auth(**kwargs):
            auth_calls["count"] += 1
            return KotakNeoSession("tok2", "sid2", "https://neo.example.com", "k", "UCC1")

        adapter.auth.create_session = fake_auth
        try:
            st = await adapter.get_order_status("K1")
            assert st.status == BrokerOrderStatus.COMPLETE
            assert st.filled_qty == 65
            assert st.average_price == Decimal("152.10")

            positions = await adapter.get_positions()
            assert positions == []
            assert auth_calls["count"] == 1
            assert pos_calls["count"] == 2
        finally:
            await adapter.logout()

    asyncio.run(run())
