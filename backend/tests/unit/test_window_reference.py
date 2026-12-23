from datetime import timedelta
from decimal import Decimal as D

import pytest

from src.core.conditions import InstrumentSide
from tests.unit.test_engine_e2e import Harness, clean_db, trading_day
from tests.unit.test_multi_strike import T, confirm_opposite, make, open_all


def later_window():
    harness = Harness(trading_day())
    params = harness.engine.get_params()
    params.update(trigger_window_start="10:00", trigger_window_end="10:05")
    harness.engine.get_params = lambda: params
    harness.set_chain(spot="25017")
    return harness


async def test_window_reference_survives_restart_and_pool_edit_without_legacy_abort():
    h = later_window()
    await h.engine.initialize()
    await h.at(9, 59, 59)
    assert h.engine.selector is None and h.state["spot_open"] == 25000
    await h.at(10, 0)
    assert h.state["window_reference"] == 25017
    assert h.state["pool"]["ce"][0]["trigger_level"] is None
    assert h.state["pool"]["ce"][0]["strike"] == 25000
    h.data.spot = D("25300")
    await h.at(10, 0, 1)
    assert h.state["pool"]["aborted_sides"] == []
    assert not any(log[2] == "SIDE_OVERSHOOT" for log in h.logs)
    await h.engine.apply_strike_pool(h.engine.get_pool())
    restarted = later_window()
    restarted.data.spot = D("25069")
    await restarted.engine.initialize()
    await restarted.at(10, 2)
    pool = restarted.state["pool"]
    assert pool["window_reference"] == 25017 and pool["aborted_sides"] == []
    assert not pool["ce"][0]["level_eligible"]
    assert await restarted.engine.update_trigger_window("10:05", "10:10")
    await restarted.at(10, 5)
    pool = restarted.state["pool"]
    assert pool["window_reference"] == 25069 and pool["aborted_sides"] == []
    assert restarted.state["spot_open"] == 25000 and pool["direction"] == "NEUTRAL"


@pytest.mark.parametrize("offset_seconds", [None, -10, -1, 1])
async def test_unknown_stale_pre_window_or_future_quote_cannot_seed(offset_seconds):
    h = later_window()
    h.data.now = lambda: None if offset_seconds is None else h.clock.now() + timedelta(seconds=offset_seconds)
    await h.engine.initialize()
    await h.at(10, 0)
    assert h.engine.selector is None
    h.data.now = h.clock.now
    await h.at(10, 1)
    assert h.engine.selector is None


async def test_opening_quote_observed_in_time_can_be_processed_after_deadline():
    h = later_window()
    await h.engine.initialize()
    await h.at(9, 59, 59)
    h.data.now = lambda: h.clock.now() - timedelta(seconds=2)
    await h.at(10, 0, 11)
    assert h.state["window_reference"] == 25017


async def test_late_quote_cannot_seed_window():
    h = later_window()
    await h.engine.initialize()
    await h.at(10, 0, 11)
    assert h.engine.selector is None
    assert any(log[2] == "WINDOW_REFERENCE_MISSED" for log in h.logs)


async def test_missed_reference_reports_missing_broker_timestamp():
    h = later_window()
    h.data.now = lambda: None
    await h.engine.initialize()
    await h.at(10, 0, 11)
    assert any(log[2] == "WINDOW_REFERENCE_MISSED" and "no usable broker timestamp" in log[3]
               for log in h.logs)


@pytest.mark.parametrize("side", [InstrumentSide.CE, InstrumentSide.PE])
def test_crossing_reversal_overshoot_and_opposite_side(side):
    sel = make(ce=(50, 150), pe=(-50, -150))
    open_all(sel)
    sign = 1 if side == InstrumentSide.CE else -1
    primary = next(s for s in sel.slots if s.side == side)
    sel.on_option_open(primary.symbol, D("110"))
    def tick(delta):
        sel.on_spot_tick(D(25000 + sign * delta))
    tick(60)
    assert sel.level_reached(primary)
    assert sel.on_option_tick(primary.symbol, D("111"), T(0)) is None
    tick(49)
    assert not sel.level_reached(primary)
    tick(50)
    confirm_opposite(sel, side)
    assert sel.on_option_tick(primary.symbol, D("112"), T(3)) is None
    tick(151)
    tick(50)
    assert side in sel.aborted_sides
    assert sel.on_option_tick(primary.symbol, D("113"), T(4)) is None
    tick(-150)
    opposite = next(s for s in sel.slots if s.side != side)
    sel.on_option_open(opposite.symbol, D("110"))
    assert opposite.side not in sel.aborted_sides
    confirm_opposite(sel, opposite.side)
    assert sel.on_option_tick(opposite.symbol, D("111"), T(3)) is None
    assert sel.on_option_tick(opposite.symbol, D("112"), T(4)).symbol == opposite.symbol


async def test_explicit_daily_limit_blocks_second_window(monkeypatch):
    h = later_window()
    monkeypatch.setattr(h.engine.settings.risk, "max_trades_per_day", 1)
    await h.engine.initialize()
    await h.at(10, 0)
    h.engine.guard.on_entry_submitted()
    h.engine.guard.on_position_closed(h.clock.now())
    assert not await h.engine.update_trigger_window("10:05", "10:10")
    assert not h.engine.guard.can_enter(h.clock.now()).allowed

