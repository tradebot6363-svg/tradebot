"""Production-hardening unit tests for live execution resilience, cancel confirmation,
exchange-SL recovery, missing-bid exit fallback, and thread-safe Parquet tick flushing."""
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal as D

import httpx
import pytest
from sqlalchemy import delete

from config.settings import global_settings
from src.brokers.base import IBrokerAdapter
from src.brokers.kotakneo.adapter import KotakNeoBrokerAdapter
from src.brokers.kotakneo.auth import KotakNeoSession
from src.brokers.models import (
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerOrderSide,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    OrderStatusInfo,
    Quote,
)
from src.brokers.mock.paper_broker import PaperBrokerAdapter
from src.core.clock import IST
from src.data.parquet_sink import DailyTickParquetSink
from src.storage import models
from src.storage.session import AsyncSessionLocal, engine as db_engine, init_db
from tests.unit.test_engine_e2e import Harness, run_to_entry, trading_day


@pytest.fixture(autouse=True)
async def _reset_db():
    await init_db()
    async with db_engine.begin() as conn:
        for table in reversed(models.Base.metadata.sorted_tables):
            await conn.execute(delete(table))
    yield
    await db_engine.dispose()


async def test_cancelled_exchange_sl_is_detected_and_restored():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    pos = h.engine.ctx.position
    assert pos is not None and pos.sl_order is not None
    old_sl_id = pos.sl_order.broker_order_id

    # Simulate broker/RMS externally cancelling the resting SL order.
    assert await h.broker.cancel_order(old_sl_id)

    await h.at(9, 15, 7)
    assert pos.sl_order is not None
    assert pos.sl_order.broker_order_id != old_sl_id
    assert any(log[2] == "EXCHANGE_SL_CANCELLED" for log in h.logs)


async def test_exit_uses_fresh_ltp_when_depth_bid_is_missing():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)

    orig_get_quotes = h.data.get_quotes

    async def no_bid_quotes(instruments):
        out = await orig_get_quotes(instruments)
        for q in out.values():
            q.bid = None
        return out

    h.data.get_quotes = no_bid_quotes
    h.data.opt["NIFTY25050CE"] = D("100")  # breaches SL
    await h.at(9, 15, 4)

    assert h.engine.ctx.position is None
    assert any(log[2] == "EXIT_BID_FALLBACK_LTP" for log in h.logs)
    assert (await h.broker.get_positions()) == []


async def test_cancel_and_confirm_waits_for_async_broker_cancel():
    h = Harness(trading_day())
    h.data.spot = D("25050")
    await run_to_entry(h)
    pos = h.engine.ctx.position
    assert pos is not None and pos.sl_order is not None

    sl_id = pos.sl_order.broker_order_id
    checks = {"n": 0}
    orig_status = h.broker.get_order_status

    async def delayed_cancel_status(order_id):
        if order_id == sl_id:
            checks["n"] += 1
            if checks["n"] == 3:  # right after cancel(): simulate "cancel pending" -> OPEN
                return OrderStatusInfo(order_id=order_id, status=BrokerOrderStatus.OPEN)
        return await orig_status(order_id)

    h.broker.get_order_status = delayed_cancel_status
    h.data.opt["NIFTY25050CE"] = D("100")
    await h.at(9, 15, 4)

    assert checks["n"] >= 4
    assert h.engine.ctx.position is None
    assert not any(log[2] == "SL_CANCEL_UNCONFIRMED" for log in h.logs)
    assert (await h.broker.get_positions()) == []


def test_parquet_sink_preserves_ticks_and_restores_on_write_error(tmp_path, monkeypatch):
    sink = DailyTickParquetSink(str(tmp_path))
    t0 = datetime(2026, 12, 23, 9, 15, 0, tzinfo=IST)
    sink.record_tick(t0, "NIFTY26DEC25400CE", D("150.25"))

    def broken_write(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("src.data.parquet_sink.pq.write_table", broken_write)
    with pytest.raises(OSError):
        sink.flush_to_disk("2026-12-23")

    assert len(sink._buffer) == 1
    assert sink._buffer[0]["symbol"] == "NIFTY26DEC25400CE"


def test_kotakneo_json_session_expiry_triggers_reauth():
    auth_calls = {"count": 0}
    pos_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/quick/user/positions"):
            pos_calls["count"] += 1
            if pos_calls["count"] == 1:
                return httpx.Response(200, json={"stat": "Not_Ok", "emsg": "Invalid session token"})
            return httpx.Response(200, json={"stat": "Ok", "data": []})
        return httpx.Response(404)

    async def run():
        adapter = KotakNeoBrokerAdapter("k", "UCC1", "9876543210", "123456", "JBSWY3DPEHPK3PXP")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        adapter._session = KotakNeoSession("tok1", "sid1", "https://neo.example.com", "k", "UCC1")

        async def fake_auth(**kwargs):
            auth_calls["count"] += 1
            return KotakNeoSession("tok2", "sid2", "https://neo.example.com", "k", "UCC1")

        adapter.auth.create_session = fake_auth
        try:
            assert await adapter.get_positions() == []
            assert auth_calls["count"] == 1
            assert pos_calls["count"] == 2
        finally:
            await adapter.logout()

    asyncio.run(run())
