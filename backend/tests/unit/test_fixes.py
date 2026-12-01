"""Regression tests for bugs found in the code review."""
from datetime import datetime, date
from decimal import Decimal as D

import pytest

from config.settings import global_settings
from src.core.charges import round_trip_charges, round_to_tick
from src.core.conditions import ConditionEngine, InstrumentSide, OppositeAction
from src.core.multi_strike import MultiStrikeSelector
from src.core.risk import DynamicPositionRiskManager, PreTradeRiskConfig, check_pre_trade, RiskRejectReason
from src.brokers.models import InstrumentInfo
from src.api.routes.reports import compute_summary
from src.api import auth


def test_charges_use_current_rates():
    c = round_trip_charges(D("100"), D("120"), 65, global_settings.paper_engine)
    assert c.brokerage == D("40.00")
    assert c.stt == D("11.70")                       # 0.15% of sell value 7,800
    assert c.total == c.brokerage + c.stt + c.exchange_fee + c.gst + c.stamp_duty + c.sebi_fee


def test_tick_rounding():
    assert round_to_tick(D("104.37")) == D("104.35")
    assert round_to_tick(D("104.38")) == D("104.40")


def test_sell_action_no_longer_silently_buys():
    with pytest.raises(ValueError):
        ConditionEngine(InstrumentSide.PE, D("100"), opposite_action=OppositeAction.SELL)


def test_zero_trailing_step_is_rejected_not_divided_by_zero():
    with pytest.raises(ValueError):
        DynamicPositionRiskManager(D("100"), 65, D("20"), D("40"), True, D("15"), D("0"))


def test_pre_trade_checks():
    cfg = PreTradeRiskConfig(D("2"), 100, D("200000"), 10, D("5000"))
    ok = dict(bid=D("99.5"), ask=D("100"), depth_qty=500, order_value=D("6500"), lots=1, day_pnl=D("0"))
    assert check_pre_trade(cfg, **ok) is None
    assert check_pre_trade(cfg, **{**ok, "ask": D("103")}) == RiskRejectReason.SPREAD_TOO_WIDE
    assert check_pre_trade(cfg, **{**ok, "day_pnl": D("-5000")}) == RiskRejectReason.MAX_DAILY_LOSS_EXCEEDED
    assert check_pre_trade(cfg, **{**ok, "depth_qty": 10}) == RiskRejectReason.DEPTH_TOO_THIN


def _inst(name, typ, strike, expiry):
    return InstrumentInfo(1, 1, f"{name}{strike}{typ}", name, D("0"), expiry, D(strike), D("0.05"), 65, typ, "NFO-OPT", "NFO")


def test_nearest_expiry_is_per_underlying():
    insts = [_inst("FINNIFTY", "CE", 23000, datetime(2026, 12, 1)),     # earlier expiry of ANOTHER index
             _inst("NIFTY", "CE", 25000, datetime(2026, 12, 3))]
    assert MultiStrikeSelector._nearest_expiry(insts, date(2026, 11, 25), "NIFTY") == datetime(2026, 12, 3)


def test_report_max_drawdown_and_profit_factor():
    mk = lambda d, n, sym="NIFTY25050CE": {"date": d, "net_pnl": n, "gross_pnl": n, "charges": 0.0, "symbol": sym}
    s = compute_summary([mk("2026-11-01", 1000), mk("2026-11-02", -400), mk("2026-11-03", -300), mk("2026-11-04", 500, "NIFTY24950PE")])
    m = s["metrics"]
    assert m["max_drawdown"] == 700.0                 # peak 1000 -> trough 300
    assert m["profit_factor"] == round(1500 / 700, 2)
    assert m["net_pnl"] == 800.0 and s["breakdown"]["pe_count"] == 1


def test_auth_loopback_only_without_token():
    assert auth._authorised("127.0.0.1", None)
    assert not auth._authorised("192.168.1.9", None)
    assert not auth._authorised("192.168.1.9", "dev_token")          # old hard-coded backdoor
    assert auth._authorised("192.168.1.9", global_settings.API_SECRET_KEY)
