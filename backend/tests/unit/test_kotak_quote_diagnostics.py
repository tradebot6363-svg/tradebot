import asyncio
import json
import time
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from config.settings import AppSettings
from src.brokers.kotakneo.adapter import KotakNeoBrokerAdapter
from src.brokers.kotakneo.quote_diagnostics import QuoteDiagnostics
from src.brokers.models import InstrumentInfo
from src.main import create_broker_adapter


def test_capture_requires_explicit_paper_opt_in_and_valid_scope():
    adapter = create_broker_adapter(AppSettings(BROKER_TYPE="KOTAKNEO", TRADE_MODE="PAPER"))
    assert adapter.data_source.quote_diagnostics is None
    with pytest.raises(ValueError):
        QuoteDiagnostics("NIFTY25000CE", 180, ".")
    with pytest.raises(ValueError):
        QuoteDiagnostics("NIFTY25000CE,NIFTY25000PE", 301, ".")


async def test_synthetic_kotak_payload_capture_is_allowlisted_and_bounded(tmp_path):
    diag = QuoteDiagnostics("NIFTY25000CE,NIFTY25000PE", 120, tmp_path)
    adapter = KotakNeoBrokerAdapter("secret-key", "private-account", "phone", "pin", "secret")
    adapter.quote_diagnostics = diag
    adapter._session = type("Session", (), {"base_url": "https://example.test"})()
    inst = InstrumentInfo(1, 1, "NIFTY25000CE", "NIFTY", Decimal(0), None, Decimal(25000), Decimal("0.05"), 65, "CE", "nse_fo", "NFO")
    row = {"exchange": "nse_fo", "exchange_token": "1", "display_symbol": inst.tradingsymbol,
           "ltp": "125.50", "lstup_time": "1757915078", "last_updated": "1757915079",
           "timestamp": "1757915080", "last_traded_time": "1757915077", "sequence_number": "1234",
           "authorization": "private-credential", "account_id": "private-account", "token": "private-token"}
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[row])))
    try:
        quote = (await adapter.get_quotes([inst]))[inst.tradingsymbol]
        assert quote.observed_at == datetime.fromtimestamp(1757915078, timezone.utc)
        previous = (quote.observed_at, Decimal("125.00"))
        diag.decision(inst.tradingsymbol, quote, previous, "Pair offset 0: inconsistent broker timestamp")
        diag.started = time.monotonic() - 121
        diag.raw(inst.tradingsymbol, row, "lstup_time", quote.observed_at, datetime.now(timezone.utc))
    finally:
        await adapter._client.aclose()
        diag.close()
    text = diag.path.read_text(encoding="utf-8")
    records = [json.loads(line) for line in text.splitlines()]
    assert [record["event"] for record in records] == ["broker_quote", "selector_decision", "capture_complete"]
    raw, decision = records[:2]
    assert raw["selected_timestamp_field"] == "lstup_time" and raw["sequence_fields"] == {"sequence_number": "1234"}
    assert raw["last_updated"] == "1757915079" and raw["local_receipt_time"]
    assert decision["previous_accepted_ltp"] == "125.00"
    assert decision["timestamp_comparison"] == "same timestamp with changed LTP"
    assert all(secret not in text for secret in ("secret-key", "private-account", "private-credential", "private-token"))


def test_diagnostics_does_not_enable_in_live_mode(monkeypatch):
    # A diagnostic opt-in must not add a recorder to a LIVE adapter.
    from config.settings import LIVE_CONFIRMATION_PHRASE
    settings = AppSettings(BROKER_TYPE="KOTAKNEO", TRADE_MODE="LIVE", KOTAKNEO_QUOTE_DIAGNOSTICS=True,
                           KOTAKNEO_API_KEY="key", KOTAKNEO_UCC="ucc", KOTAKNEO_MOBILE_NUMBER="123",
                           KOTAKNEO_MPIN="1234", KOTAKNEO_TOTP_SECRET="secret",
                           CONFIRM_LIVE_TRADING_PHRASE=LIVE_CONFIRMATION_PHRASE)
    assert create_broker_adapter(settings).quote_diagnostics is None


async def test_paper_engine_records_actual_selector_rejection(tmp_path):
    from tests.unit.test_engine_e2e import Harness, trading_day
    diag = QuoteDiagnostics("NIFTY25000CE,NIFTY25000PE", 120, tmp_path)
    h = Harness(trading_day())
    h.data.quote_diagnostics = diag
    h.set_chain(spot="25000")
    h.data.now = lambda: h.clock.now().replace(second=0)
    try:
        await h.engine.initialize()
        await h.at(9, 15)
        h.data.spot = Decimal("25001")
        await h.at(9, 15, 1)
        h.data.opt["NIFTY25000CE"] += Decimal("1")
        await h.at(9, 15, 2)
        assert not h.engine.ctx.pending and not h.engine.ctx.positions
    finally:
        diag.close()
    records = [json.loads(line) for line in diag.path.read_text(encoding="utf-8").splitlines()]
    rejected = [record for record in records if record.get("contract") == "NIFTY25000CE"
                and record.get("phase") == "selector" and record.get("rejection_reason")]
    assert any("inconsistent broker timestamp" in item["rejection_reason"] and
               item["timestamp_comparison"] == "same timestamp with changed LTP" and
               item["previous_accepted_ltp"] for item in rejected)
