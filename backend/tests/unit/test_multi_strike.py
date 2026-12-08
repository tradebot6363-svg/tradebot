"""Tests for the client's multi-strike requirement + no-consecutive-entry rule."""
from datetime import datetime, date
from decimal import Decimal as D
import pytest

from src.brokers.models import InstrumentInfo
from src.core.conditions import InstrumentSide, OppositeAction
from src.core.entry_guard import EntryGuard
from src.core.multi_strike import MultiStrikeSelector, StrikePoolConfig, StrikeSlot
from src.core.race_arbiter import RaceArbiter


def T(sec=0, minute=15):
    return datetime(2026, 11, 23, 9, minute, sec)


def make(max_trades=1, ce=(250, 500, 50), pe=(-50, -100, -250), **kw):
    cfg = StrikePoolConfig(
        ce_slots=[StrikeSlot(InstrumentSide.CE, o) for o in ce],
        pe_slots=[StrikeSlot(InstrumentSide.PE, o) for o in pe],
        ce_default_average=D("100"), pe_default_average=D("95"), **kw)
    sel = MultiStrikeSelector(cfg, RaceArbiter("09:15", "09:20"), EntryGuard(max_trades))
    sel.start_session(D("25000"))
    return sel


def open_all(sel, ce_open="105", pe_open="100"):
    for s in sel.slots:
        sel.on_option_open(s.symbol, D(ce_open if s.side == InstrumentSide.CE else pe_open))


def confirm_opposite(sel, primary_side, first_second=1):
    opposite_side = InstrumentSide.PE if primary_side == InstrumentSide.CE else InstrumentSide.CE
    slot = next(s for s in sel.slots if s.side == opposite_side)
    sel.on_option_open(slot.symbol, D("90"))
    for second in (first_second, first_second + 1):
        sel.on_option_tick(slot.symbol, D("90"), T(second))


def test_strike_buttons_resolve_from_open():
    sel = make()
    assert [s.strike for s in sel.config.ce_slots] == [25250, 25500, 25050]
    assert [s.strike for s in sel.config.pe_slots] == [24950, 24900, 24750]


def test_upward_move_only_calls_trade_and_one_winner():
    sel = make(); open_all(sel)
    sel.on_spot_tick(D("25030"))                       # market above open
    confirm_opposite(sel, InstrumentSide.CE)
    ce = sel.config.ce_slots[0].symbol
    assert sel.on_option_tick(ce, D("101"), T(3)) is None   # 1/2
    sig = sel.on_option_tick(ce, D("102"), T(4))            # 2/2
    assert sig is not None and sig.symbol == ce and sig.instrument_side == InstrumentSide.CE
    # every other strike (CE and PE) is now locked out
    for s in sel.slots:
        if s.symbol != ce:
            assert sel.on_option_tick(s.symbol, D("200"), T(3)) is None
    assert sel.guard.trades_today == 1


def test_puts_never_trade_in_an_up_move():
    sel = make(); open_all(sel)
    sel.on_spot_tick(D("25030"))
    pe = sel.config.pe_slots[0].symbol
    for k in range(1, 6):
        assert sel.on_option_tick(pe, D("120"), T(k)) is None


def test_downward_move_selects_put():
    sel = make(); open_all(sel)
    sel.on_spot_tick(D("24970"))
    confirm_opposite(sel, InstrumentSide.PE)
    pe = sel.config.pe_slots[1].symbol
    sel.on_option_tick(pe, D("101"), T(3))
    sig = sel.on_option_tick(pe, D("102"), T(4))
    assert sig is not None and sig.instrument_side == InstrumentSide.PE


def test_flat_market_is_no_trade_even_with_opposite_action_enabled():
    sel = make(opposite_action=OppositeAction.BUY_OPPOSITE); open_all(sel)
    sel.on_spot_tick(D("25000"))                       # == open
    for s in sel.slots:
        for k in (1, 2, 3):
            assert sel.on_option_tick(s.symbol, D("96"), T(k)) is None


def test_deadband_filters_small_moves():
    sel = make(direction_deadband_points=D("10")); open_all(sel)
    sel.on_spot_tick(D("25005"))
    ce = sel.config.ce_slots[0].symbol
    for k in (1, 2, 3):
        assert sel.on_option_tick(ce, D("110"), T(k)) is None


def test_first_confirmed_strike_wins_race():
    sel = make(); open_all(sel); sel.on_spot_tick(D("25040"))
    confirm_opposite(sel, InstrumentSide.CE)
    a, b = sel.config.ce_slots[0].symbol, sel.config.ce_slots[1].symbol
    sel.on_option_tick(a, D("101"), T(3)); sel.on_option_tick(b, D("101"), T(3))
    sig_b = sel.on_option_tick(b, D("102"), T(4))      # b confirms first
    assert sig_b is not None and sig_b.symbol == b
    assert sel.on_option_tick(a, D("102"), T(2)) is None


def test_window_is_seconds_accurate():
    sel = make(); open_all(sel); sel.on_spot_tick(D("25040"))
    ce = sel.config.ce_slots[0].symbol
    assert sel.on_option_tick(ce, D("101"), T(30, minute=20)) is None     # 09:20:30 -> outside
    assert sel.on_option_tick(ce, D("101"), T(0, minute=14)) is None       # 09:14:00 -> before


def test_condition1_option_open_below_average_blocks_entry():
    sel = make(); open_all(sel, ce_open="90"); sel.on_spot_tick(D("25040"))
    ce = sel.config.ce_slots[0].symbol
    for k in (1, 2, 3):
        assert sel.on_option_tick(ce, D("120"), T(k)) is None


# ---------------- NO CONSECUTIVE ENTRY ----------------
def test_default_is_one_entry_per_day_even_after_exit():
    sel = make(max_trades=1); open_all(sel); sel.on_spot_tick(D("25040"))
    confirm_opposite(sel, InstrumentSide.CE)
    ce = sel.config.ce_slots[0].symbol
    sel.on_option_tick(ce, D("101"), T(3)); assert sel.on_option_tick(ce, D("102"), T(4))
    sel.on_trade_closed(T(30))
    other = sel.config.ce_slots[1].symbol
    for k in range(31, 40):                           # still in window, other strike, plenty of ticks
        assert sel.on_option_tick(other, D("150"), T(k)) is None
        assert sel.on_option_tick(ce, D("150"), T(k)) is None


def test_second_trade_requires_window_replacement_and_gap():
    cfg = StrikePoolConfig(
        ce_slots=[StrikeSlot(InstrumentSide.CE, o) for o in (250, 500, 50)],
        pe_slots=[StrikeSlot(InstrumentSide.PE, o) for o in (-50, -100, -250)],
        ce_default_average=D("100"), pe_default_average=D("95"),
    )
    sel = MultiStrikeSelector(
        cfg,
        RaceArbiter("09:15", "09:20"),
        EntryGuard(max_trades_per_day=None, min_gap_seconds_between_entries=20, one_trade_per_window=True),
    )
    sel.start_session(D("25000"))
    open_all(sel); sel.on_spot_tick(D("25040"))
    confirm_opposite(sel, InstrumentSide.CE)
    ce = sel.config.ce_slots[0].symbol
    sel.on_option_tick(ce, D("101"), T(3)); assert sel.on_option_tick(ce, D("102"), T(4))
    sel.on_trade_closed(T(10))
    # Even after dips & re-qualifying ticks inside the SAME window, no second trade fires
    assert sel.on_option_tick(ce, D("99"), T(15)) is None
    assert sel.on_option_tick(ce, D("101"), T(25)) is None
    assert sel.on_option_tick(ce, D("102"), T(35)) is None

    # After replacing the window, cooldown since last exit is still enforced
    sel.guard.on_window_replaced()
    sel.on_window_replaced()
    assert sel.on_option_tick(ce, D("101"), T(20)) is None   # within 20s cooldown (1/2)
    confirm_opposite(sel, InstrumentSide.CE, first_second=28)
    sig = sel.on_option_tick(ce, D("102"), T(31))            # 2/2 after gap
    assert sig is not None
    assert sel.guard.trades_today == 2


def test_restart_cannot_create_second_entry():
    sel = make(max_trades=1)                           # brand-new process after a crash
    open_all(sel); sel.on_spot_tick(D("25040"))
    sel.restore_after_restart(trades_today=1, position_open=False, now=T(5))
    for s in sel.config.ce_slots:
        for k in (6, 7, 8):
            assert sel.on_option_tick(s.symbol, D("150"), T(k)) is None


def test_restart_with_open_position_blocks_entry():
    sel = make(max_trades=3)
    open_all(sel); sel.on_spot_tick(D("25040"))
    sel.restore_after_restart(trades_today=1, position_open=True, now=T(5))
    ce = sel.config.ce_slots[0].symbol
    for k in (6, 7, 8):
        assert sel.on_option_tick(ce, D("150"), T(k)) is None


# ---------------- config validation / contract resolution ----------------
def test_validation_rejects_duplicate_offsets_and_missing_average():
    cfg = StrikePoolConfig.default()
    cfg.ce_slots[1].offset_points = cfg.ce_slots[0].offset_points
    with pytest.raises(ValueError):
        MultiStrikeSelector(cfg, RaceArbiter(), EntryGuard())
    cfg = StrikePoolConfig.default(ce_avg=D("0"))
    with pytest.raises(ValueError):
        MultiStrikeSelector(cfg, RaceArbiter(), EntryGuard())
    cfg = StrikePoolConfig.default()
    cfg.dual_confirmation = False
    with pytest.raises(ValueError, match="dual_confirmation must be enabled"):
        MultiStrikeSelector(cfg, RaceArbiter(), EntryGuard())


def test_variable_slot_counts_are_supported():
    cfg = StrikePoolConfig.default()
    cfg.ce_slots.extend([
        StrikeSlot(InstrumentSide.CE, 300),
        StrikeSlot(InstrumentSide.CE, 350),
    ])
    cfg.pe_slots.pop()
    errors, _ = cfg.validate()
    assert not errors
    selector = MultiStrikeSelector(cfg, RaceArbiter(), EntryGuard())
    selector.start_session(D("25000"))
    assert len(selector.config.ce_slots) == 5
    assert len(selector.config.pe_slots) == 2


def test_slot_count_limits_are_enforced():
    cfg = StrikePoolConfig.default()
    cfg.ce_slots = [StrikeSlot(InstrumentSide.CE, 50 * (i + 1)) for i in range(21)]
    errors, _ = cfg.validate()
    assert any("between 1 and 20" in e for e in errors)


def test_contract_resolution_and_unavailable_strike():
    exp = datetime(2026, 11, 26)
    def inst(strike, typ, tok):
        return InstrumentInfo(instrument_token=tok, exchange_token=tok,
            tradingsymbol=f"NIFTY26NOV{strike}{typ}", name="NIFTY", last_price=D("100"),
            expiry=exp, strike=D(str(strike)), tick_size=D("0.05"), lot_size=50,
            instrument_type=typ, segment="NFO-OPT", exchange="NFO")
    chain = [inst(25250, "CE", 1), inst(24950, "PE", 2)]       # 25500/25050 CE & others missing
    cfg = StrikePoolConfig.default()
    cfg.ce_slots[0].offset_points = 250; cfg.ce_slots[1].offset_points = 500; cfg.ce_slots[2].offset_points = 50
    sel = MultiStrikeSelector(cfg, RaceArbiter(), EntryGuard())
    sel.start_session(D("25000"), instruments=chain, today=date(2026, 11, 23))
    assert cfg.ce_slots[0].symbol == "NIFTY26NOV25250CE" and cfg.ce_slots[0].resolved
    assert cfg.ce_slots[1].resolved is False                 # 25500 not listed -> never trades
    assert cfg.pe_slots[0].symbol == "NIFTY26NOV24950PE"
    snap = sel.snapshot()
    assert snap["ce"][1]["status"] == "UNAVAILABLE"


def test_dual_confirmation_requires_opposite_side_condition_and_fresh_tick():
    cfg = StrikePoolConfig(
        ce_slots=[StrikeSlot(InstrumentSide.CE, o) for o in (50, 100, 250)],
        pe_slots=[StrikeSlot(InstrumentSide.PE, o) for o in (-50, -100, -250)],
        ce_default_average=D("100"), pe_default_average=D("95"),
        dual_confirmation=True, confirm_ticks=2,
    )
    sel = MultiStrikeSelector(cfg, RaceArbiter("09:15", "09:20"), EntryGuard())
    sel.start_session(D("25000")); open_all(sel, ce_open="105", pe_open="90")
    sel.on_spot_tick(D("25030"))
    ce = sel.config.ce_slots[0].symbol
    pe = sel.config.pe_slots[0].symbol
    # CE primary condition qualifies, but no PE confirmation has been observed.
    assert sel.on_option_tick(ce, D("101"), T(1)) is None
    assert sel.on_option_tick(ce, D("102"), T(2)) is None
    # PE opposite-side confirmation: Open < average and LTP < average.
    assert sel.on_option_tick(pe, D("90"), T(3)) is None
    assert sel.on_option_tick(ce, D("103"), T(4)) is None
    assert sel.snapshot()["pe"][0]["dual_confirmations"] == 1
    assert sel.on_option_tick(pe, D("90"), T(5)) is None
    sig = sel.on_option_tick(ce, D("104"), T(6))
    assert sig is not None and sig.symbol == ce


def test_dual_confirmation_requires_consecutive_ticks_and_resets_on_failure():
    cfg = StrikePoolConfig(
        ce_slots=[StrikeSlot(InstrumentSide.CE, 50)],
        pe_slots=[StrikeSlot(InstrumentSide.PE, -50)],
        ce_default_average=D("100"), pe_default_average=D("95"),
        dual_confirmation=True, confirm_ticks=2,
    )
    sel = MultiStrikeSelector(cfg, RaceArbiter("09:15", "09:20"), EntryGuard())
    sel.start_session(D("25000")); open_all(sel, ce_open="105", pe_open="90")
    sel.on_spot_tick(D("25030"))
    ce, pe = cfg.ce_slots[0].symbol, cfg.pe_slots[0].symbol

    sel.on_option_tick(ce, D("101"), T(1))
    sel.on_option_tick(pe, D("90"), T(2))
    sel.on_option_tick(pe, D("95"), T(3))  # failed tick breaks the opposite-side streak
    assert sel.on_option_tick(ce, D("102"), T(4)) is None
    assert sel.snapshot()["pe"][0]["dual_confirmations"] == 0

    sel.on_option_tick(pe, D("90"), T(5))
    assert sel.on_option_tick(ce, D("103"), T(6)) is None
    sel.on_option_tick(pe, D("90"), T(7))
    signal = sel.on_option_tick(ce, D("104"), T(8))
    assert signal is not None and signal.symbol == ce


def test_snapshot_reports_effective_default_average():
    sel = make()
    row = sel.snapshot()["ce"][0]
    assert row["average"] == 100
    assert row["dual_confirmations"] == 0
    assert row["dual_confirmed"] is False


def test_dual_confirmation_expires_when_opposite_feed_is_stale():
    cfg = StrikePoolConfig(
        ce_slots=[StrikeSlot(InstrumentSide.CE, o) for o in (50, 100, 250)],
        pe_slots=[StrikeSlot(InstrumentSide.PE, o) for o in (-50, -100, -250)],
        ce_default_average=D("100"), pe_default_average=D("95"),
        dual_confirmation=True, confirm_ticks=1,
        opposite_confirmation_max_age_seconds=D("2"),
    )
    sel = MultiStrikeSelector(cfg, RaceArbiter("09:15", "09:20"), EntryGuard())
    sel.start_session(D("25000")); open_all(sel, ce_open="105", pe_open="90")
    sel.on_spot_tick(D("25030"))
    ce = sel.config.ce_slots[0].symbol
    pe = sel.config.pe_slots[0].symbol
    sel.on_option_tick(pe, D("90"), T(1))
    # The opposite-side confirmation is now >2 seconds old.
    assert sel.on_option_tick(ce, D("101"), T(4)) is None
