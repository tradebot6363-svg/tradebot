"""Synthetic observations for the provisional paired paper policy."""
from tests.unit.test_engine_e2e import clean_db
from decimal import Decimal as D

import pytest

from src.brokers.models import Quote
from src.core.conditions import InstrumentSide as Side
from src.core.entry_guard import EntryGuard
from src.core.multi_strike import StrikePoolConfig, StrikeSlot
from src.core.paired_strategy import PairedSelector
from src.core.race_arbiter import RaceArbiter
from tests.unit.test_multi_strike import T


def selector(offsets=(50, 0, -50), **kwargs):
    def slots(side):
        return [StrikeSlot(side, o, D(139)) for o in offsets]
    cfg = StrikePoolConfig(slots(Side.CE), slots(Side.PE), strategy_version="paired_v1", **kwargs)
    sel = PairedSelector(cfg, RaceArbiter(), EntryGuard(None))
    sel.start_session(D(25989))
    return sel


def poll(sel, sec, spot, ce, pe, opens=(148, 105), stamp=None, override=None):
    now = T(sec)
    observed = T(sec if stamp is None else stamp)
    quotes = {}
    for s in sel.slots:
        idx = 0 if s.side == Side.CE else 1
        price = (override or {}).get((s.offset_points, s.side), (ce, pe)[idx])
        quotes[s.symbol] = Quote(s.symbol, D(price), open=D(opens[idx]), observed_at=observed)
    return sel.evaluate_batch(Quote("spot", D(spot), observed_at=now), quotes, now, 3)


def test_client_reversal_and_one_window_token():
    sel = selector()
    assert [s.strike for s in sel.config.ce_slots] == [26050, 26000, 25950]
    assert not poll(sel, 0, 26020, 155, 90)
    assert not poll(sel, 1, 25980, 145, 130)
    assert not poll(sel, 2, 25960, 125, 138)
    assert not poll(sel, 3, 25960, 124, 139)
    assert not poll(sel, 4, 25960, 124, 139, stamp=3)
    signal = poll(sel, 5, 25960, 123, 142)
    assert signal.symbol == "NIFTY26000PE" and "A=139" in signal.reason
    assert not poll(sel, 6, 25960, 122, 143)


@pytest.mark.parametrize("spot", [25990, 26050])
def test_upper_can_win_before_atm_without_level_gate_or_abort(spot):
    sel = selector()
    for sec, ce in enumerate([138, 139, 142]):
        sig = poll(sel, sec, spot, 135, 130-sec, (120, 150), override={(50, Side.CE):ce})
    assert sig.symbol == "NIFTY26050CE" and not sel.aborted_sides


@pytest.mark.parametrize("spot,opens,ce,pe", [
    (25989,(120,150),[138,139,142],[130,129,128]),
    (26020,(139,150),[138,139,142],[130,129,128]),
    (26020,(148,150),[138,139,142],[130,129,128]),
    (26020,(120,100),[138,139,142],[110,109,108]),
    (25980,(148,105),[145,144,143],[138,139,142]),
    (26020,(120,150),[140,141,142],[130,129,128]),
])
def test_blocked_comparisons(spot, opens, ce, pe):
    sel = selector()
    for sec in range(3):
        assert not poll(sel, sec, spot, ce[sec], pe[sec], opens)


def test_only_matching_opposite_confirms():
    sel = selector()
    for sec, price in enumerate([138,139,142]):
        assert not poll(sel,sec,25990,135,130,(120,150),
                        override={(0,Side.CE):price,(0,Side.PE):145})


def test_stale_resets_crossing():
    sel = selector()
    assert not poll(sel,0,26000,138,130,(120,150))
    assert not poll(sel,4,26000,139,129,(120,150),stamp=0)
    for sec in (5,6,7):
        assert not poll(sel,sec,26000,142,128,(120,150))


def test_duplicate_or_missing_shared_average_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        selector((0,0))
    cfg = selector().config
    cfg.ce_slots[0].average = None
    assert cfg.validate()[0]
    cfg.ce_slots[0].average = D(140)
    assert cfg.validate()[0]

async def test_paired_engine_paper_entry_edit_restart_and_exit(clean_db):
    from sqlalchemy import select
    from src.storage.models import Signal
    from src.storage.session import AsyncSessionLocal
    from tests.unit.test_window_reference import later_window

    h = later_window()
    config = selector((0,)).config
    h.engine.get_pool = lambda: config
    h.data.spot = D(25050)
    ce, pe = "NIFTY25050CE", "NIFTY25050PE"
    h.data.open.update({ce:D(120), pe:D(150)})
    original = h.data.get_quotes
    async def stamped(instruments):
        result = await original(instruments)
        for q in result.values():
            q.observed_at = h.clock.now()
        return result
    h.data.get_quotes = stamped
    await h.engine.initialize()
    await h.at(10,0)
    assert h.state["window_reference"] == 25050
    h.data.spot = D(25051)
    h.data.opt[pe] = D(130)
    for sec, price in enumerate([138,139], 1):
        h.data.opt[ce] = D(price)
        await h.at(10,0,sec)
    await h.engine.apply_strike_pool(config)
    for sec, price in enumerate([142,142,138,139,142], 3):
        h.data.opt[ce] = D(price)
        await h.at(10,0,sec)
        if sec < 7:
            assert not h.engine.ctx.positions
    assert h.engine.ctx.position.symbol == ce
    with pytest.raises(ValueError, match="positions"):
        await h.engine.apply_strike_pool(config)
    async with AsyncSessionLocal() as db:
        row = (await db.scalars(select(Signal))).one()
        assert "paired_v1 average=139" in row.arbitration_note
    await h.at(10,5)
    assert not h.engine.ctx.positions and h.engine.guard.window_traded
    restarted = later_window()
    restarted.engine.get_pool = lambda: config
    await restarted.engine.initialize()
    await restarted.at(10,4)
    assert restarted.engine.guard.window_traded and restarted.state["window_reference"] == 25050


async def test_paired_saved_config_blocks_live_engine(clean_db, monkeypatch):
    from tests.unit.test_window_reference import later_window
    h = later_window()
    h.engine.get_pool = lambda: selector((0,)).config
    monkeypatch.setattr(h.engine.settings, "TRADE_MODE", "LIVE")
    await h.engine.initialize()
    await h.at(10,0)
    assert "requires paper mode" in h.engine.ctx.skip_reason
    assert h.engine.selector is None and not h.engine.ctx.pending

async def test_paired_api_roundtrip_and_legacy_client_protection(clean_db, tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.api.routes import strikes
    from src.storage.repository import StrikePoolRepository
    from src.storage.session import AsyncSessionLocal
    monkeypatch.setattr(strikes, "POOL_FILE", tmp_path / "pool.json")
    monkeypatch.setattr(strikes, "get_engine", lambda: None)
    monkeypatch.setattr(strikes, "pool_config", strikes._default_config())
    monkeypatch.setattr(strikes, "current_settings", dict(strikes.current_settings, strike_step=50))
    cfg = selector().config
    cfg.ce_default_average = cfg.pe_default_average = D(1)
    body = strikes._to_dict(cfg)
    reply = await strikes.update_strike_pool(strikes.StrikePoolIn(**body))
    assert reply["pool"]["strategy_version"] == "paired_v1"
    await strikes.load_pool()
    assert strikes.pool_config.ce_slots[0].average == D(139)
    body["pe"][0]["average"] = 140
    with pytest.raises(HTTPException) as err:
        await strikes.update_strike_pool(strikes.StrikePoolIn(**body))
    assert err.value.status_code == 422
    del body["strategy_version"]
    with pytest.raises(HTTPException) as err:
        await strikes.update_strike_pool(strikes.StrikePoolIn(**body))
    assert err.value.status_code == 409
    async with AsyncSessionLocal() as db:
        assert (await StrikePoolRepository.load(db)).version == 1


def test_reversal_requires_new_crossing_and_unresolved_pair_fails_closed():
    sel = selector(direction_deadband_points=D(3))
    assert not poll(sel,0,25993,138,130,(120,150))
    assert not poll(sel,1,25993,139,129,(120,150))
    assert not poll(sel,2,25991,142,128,(120,150))
    assert not poll(sel,3,25993,142,127,(120,150))
    assert not poll(sel,4,25993,143,126,(120,150))
    with pytest.raises(ValueError, match="Missing required"):
        sel.start_session(D(25989), instruments=[])
