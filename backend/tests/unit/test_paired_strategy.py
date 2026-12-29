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
    kwargs.setdefault("opposite_confirmation_max_age_seconds", D(5))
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
    assert not poll(sel, 2, 25960, 125, 140)
    assert not poll(sel, 3, 25960, 124, 140, stamp=2)
    signal = poll(sel, 4, 25960, 123, 142)
    assert signal.symbol == "NIFTY26000PE" and "average=139" in signal.reason
    assert not poll(sel, 5, 25960, 122, 143)


@pytest.mark.parametrize("spot", [25990, 26050])
def test_upper_can_win_before_atm_without_level_gate_or_abort(spot):
    sel = selector()
    for sec, ce in enumerate([138, 140, 142]):
        sig = poll(sel, sec, spot, 135, 130-sec, (120, 150), override={(50, Side.CE):ce})
    assert sig.symbol == "NIFTY26050CE" and not sel.aborted_sides


@pytest.mark.parametrize("spot,opens,ce,pe", [
    (25989,(120,150),[140,141,142],[130,129,128]),
    (26020,(145,150),[140,141,142],[130,129,128]),
    (26020,(120,150),[138,139,139],[130,129,128]),
    (26020,(120,100),[140,141,142],[110,109,108]),
    (25980,(148,130),[145,144,143],[140,141,142]),
])
def test_blocked_comparisons(spot, opens, ce, pe):
    sel = selector()
    for sec in range(3):
        assert not poll(sel, sec, spot, ce[sec], pe[sec], opens)


def test_open_at_or_above_average_skips_even_when_ltp_above_open_and_average():
    sel = selector((0,))
    assert not poll(sel, 0, 26020, 151, 130, (150, 150))
    sig = poll(sel, 1, 26020, 152, 129, (150, 150))
    assert sig is None
    assert sel._status["NIFTY26000CE"] == "Skipped: candidate average <= open"


def test_only_matching_opposite_confirms():
    sel = selector()
    for sec, price in enumerate([138,140,142]):
        assert not poll(sel,sec,25990,135,130,(120,150),
                        override={(0,Side.CE):price,(0,Side.PE):145})


@pytest.mark.parametrize("case", ["valid", "expired", "future", "reversal", "candidate", "opposite"])
def test_claim_revalidation(case):
    sel = selector((0,))
    for sec, price in enumerate([138, 140, 142]):
        signal = poll(sel, sec, 26000, price, 130 - sec, (120, 150))
    assert signal is not None
    now = T(2)
    timestamp = T(2)
    if case == "expired":
        now = T(8)
    if case == "future":
        timestamp = T(3)
    ce = D(138 if case == "candidate" else 142)
    pe = D(151 if case == "opposite" else 128)
    spot = Quote("spot", D(25980 if case == "reversal" else 26000), observed_at=timestamp)
    quotes = {"NIFTY26000CE": Quote("NIFTY26000CE", ce, observed_at=timestamp),
              "NIFTY26000PE": Quote("NIFTY26000PE", pe, observed_at=timestamp)}
    ok, _ = sel.validate_claim(signal, spot, quotes, now, 3)
    assert ok == (case == "valid")


def test_stale_resets_confirmation_count_and_recovers():
    sel = selector()
    assert not poll(sel, 0, 26000, 140, 130, (120, 150))
    assert not poll(sel, 6, 26000, 141, 129, (120, 150), stamp=0)
    assert not poll(sel, 7, 26000, 142, 128, (120, 150))
    assert poll(sel, 8, 26000, 143, 127, (120, 150))


def test_gap_between_valid_quotes_resets_count_and_recovers():
    sel = selector((0,))
    assert not poll(sel, 0, 26000, 140, 130, (120, 150))
    assert not poll(sel, 7, 26000, 142, 128, (120, 150))
    assert poll(sel, 8, 26000, 143, 127, (120, 150))


def test_same_second_ltp_change_is_accepted_and_confirmed():
    sel = selector((0,))
    assert not poll(sel, 1, 26000, 140, 130, (120, 150), stamp=1)
    signal = poll(sel, 1, 26000, 142, 129, (120, 150), stamp=1)
    assert signal is not None and signal.symbol == "NIFTY26000CE"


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
    for sec, price in enumerate([138,140], 1):
        h.data.opt[ce] = D(price)
        await h.at(10,0,sec)
    await h.engine.apply_strike_pool(config)
    for sec, price in enumerate([142,143], 3):
        h.data.opt[ce] = D(price)
        await h.at(10,0,sec)
        if sec < 4:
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
    assert err.value.status_code == 422
    async with AsyncSessionLocal() as db:
        assert (await StrikePoolRepository.load(db)).version == 1


@pytest.mark.parametrize("invalid", [None, "", "garbage", "0", "-1", "NaN", "Infinity", "-Infinity"])
async def test_api_rejects_invalid_shared_average(clean_db, monkeypatch, invalid):
    import httpx
    from fastapi import FastAPI
    from src.api.auth import verify_token_durable
    from src.api.routes import strikes

    app = FastAPI()
    app.include_router(strikes.router)
    app.dependency_overrides[verify_token_durable] = lambda: True
    monkeypatch.setattr(strikes, "get_engine", lambda: None)
    monkeypatch.setattr(strikes, "pool_config", selector((0,)).config)
    monkeypatch.setattr(strikes, "current_settings", dict(strikes.current_settings, strike_step=50))
    body = strikes._to_dict(strikes.pool_config)
    body["ce"][0]["average"] = invalid
    body["pe"][0]["average"] = invalid
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/strikes", json=body)
    assert response.status_code == 422, response.text
    assert strikes.pool_config.ce_slots[0].average == D(139)


def test_deadband_neutral_resets_confirmations_and_unresolved_pair_fails_closed():
    sel = selector(direction_deadband_points=D(3))
    assert not poll(sel,0,25993,140,130,(120,150))
    assert not poll(sel,1,25991,141,129,(120,150))
    assert not poll(sel,2,25993,142,128,(120,150))
    assert poll(sel,3,25993,143,127,(120,150)) is not None
    with pytest.raises(ValueError, match="Missing required"):
        sel.start_session(D(25989), instruments=[])


@pytest.mark.parametrize("fault", ["missing", "stale", "unresolved", "inconsistent", "open_missing"])
def test_bad_pair_does_not_block_healthy_pair(fault):
    sel = selector((0, 50), confirm_ticks=1)
    bad = sel.config.pe_slots[0]
    if fault == "unresolved":
        bad.resolved = False
    def observe(sec, candidate):
        quotes = {s.symbol: Quote(s.symbol, D(candidate if s.side == Side.CE else 100),
                                  open=D(120 if s.side == Side.CE else 150), observed_at=T(sec))
                  for s in sel.slots}
        if fault == "missing":
            quotes.pop(bad.symbol)
        elif fault == "stale":
            quotes[bad.symbol].observed_at = T(sec - 6)
        elif fault == "open_missing":
            quotes[bad.symbol].open = None
        elif fault == "inconsistent":
            sel.last_seen[bad.symbol] = (T(sec + 1), D(99))
        return sel.evaluate_batch(Quote("spot", D(26000), observed_at=T(sec)), quotes, T(sec), 3)
    assert not observe(10, 138)
    signal = observe(11, 140)
    assert signal and signal.symbol == "NIFTY26050CE"
    assert bad.symbol not in sel.legs


def test_missing_spot_blocks_all_pairs_and_resets_crossings():
    sel = selector((0, 50), confirm_ticks=1)
    assert not poll(sel, 0, 26000, 138, 130, (120, 150))
    assert not sel.evaluate_batch(None, {}, T(1), 3)
    assert not poll(sel, 2, 26000, 139, 129, (120, 150))


def test_pair_quote_skew_at_limit_and_stale_at_selection_and_dispatch():
    sel = selector((0,), confirm_ticks=1)
    def quotes(sec, candidate, other_time):
        return {
            "NIFTY26000CE": Quote("NIFTY26000CE", D(candidate), open=D(120), observed_at=T(sec)),
            "NIFTY26000PE": Quote("NIFTY26000PE", D(100), open=D(150), observed_at=T(other_time)),
        }
    assert not sel.evaluate_batch(Quote("spot", D(26000), observed_at=T(10)), quotes(10, 138, 7), T(10), 3)
    signal = sel.evaluate_batch(Quote("spot", D(26000), observed_at=T(11)), quotes(11, 140, 8), T(11), 3)
    assert signal is not None
    ok, _ = sel.validate_claim(signal, Quote("spot", D(26000), observed_at=T(11)), quotes(11, 140, 8), T(11), 3)
    assert ok
    ok, reason = sel.validate_claim(signal, Quote("spot", D(26000), observed_at=T(12)), quotes(12, 140, 8), T(12), 3)
    assert not ok and "freshness" in reason
    sel2 = selector((0,), confirm_ticks=1)
    assert not sel2.evaluate_batch(Quote("spot", D(26000), observed_at=T(10)), quotes(10, 138, 6), T(10), 3)
    assert not sel2.legs


async def test_missing_instrument_blocks_only_its_pair_in_engine(clean_db):
    from tests.unit.test_engine_e2e import Harness, trading_day
    h = Harness(trading_day())
    h.data.insts = [i for i in h.data.insts if i.tradingsymbol != "NIFTY25000PE"]
    h.data.spot = D("25000")
    h.set_chain()
    await h.engine.initialize()
    await h.at(9, 15)
    assert isinstance(h.engine.selector, PairedSelector)
    h.data.spot = D("25001")
    h.data.opt["NIFTY25050CE"] = D("101")
    await h.at(9, 15, 1)
    h.data.opt["NIFTY25050CE"] = D("102")
    await h.at(9, 15, 2)
    assert h.engine.ctx.position and h.engine.ctx.position.symbol == "NIFTY25050CE"


async def test_old_saved_pool_requires_correction_without_legacy_fallback(clean_db):
    from tests.unit.test_window_reference import later_window
    h = later_window()
    h.engine.get_pool = lambda: StrikePoolConfig.default()
    await h.engine.initialize()
    await h.at(10, 0)
    assert "Strike pool invalid" in h.engine.ctx.skip_reason
    assert not h.engine.ctx.open_captured
    assert not h.engine.ctx.pending
    assert h.state["window_reference"] == 25017
    assert any(log[2] == "POOL_INVALID" for log in h.logs)


async def test_compatible_unversioned_pool_uses_paired_selector(clean_db):
    from tests.unit.test_window_reference import later_window
    h = later_window()
    h.data.spot = D("25050")
    config = selector((0,)).config
    config.strategy_version = "legacy"
    h.engine.get_pool = lambda: config
    await h.engine.initialize()
    await h.at(10, 0)
    assert isinstance(h.engine.selector, PairedSelector)
    assert not h.engine.selector.aborted_sides


async def test_correcting_invalid_pool_retains_window_reference(clean_db):
    from tests.unit.test_window_reference import later_window
    h = later_window()
    h.data.spot = D("25050")
    active = [StrikePoolConfig.default()]
    h.engine.get_pool = lambda: active[0]
    await h.engine.initialize()
    await h.at(10, 0)
    assert h.engine.ctx.skip_reason.startswith("Strike pool invalid:")
    fixed = selector((0,)).config
    async def publish():
        active[0] = fixed
    await h.engine.apply_strike_pool(fixed, publish=publish)
    assert h.engine.ctx.skip_reason is None
    await h.at(10, 0, 5)
    assert h.engine.ctx.window_reference == D("25050")
    assert isinstance(h.engine.selector, PairedSelector)


async def test_settings_update_waits_for_engine_cycle_lock(clean_db, monkeypatch):
    import asyncio
    from src.api.routes import settings, strikes
    from src.engine import registry
    from tests.unit.test_engine_e2e import Harness, trading_day

    h = Harness(trading_day())
    monkeypatch.setattr(registry, "engine", h.engine)
    monkeypatch.setattr(strikes, "pool_config", selector((0,)).config)
    monkeypatch.setattr(settings, "current_settings", dict(settings.current_settings))
    monkeypatch.setattr(strikes, "current_settings", settings.current_settings)
    request = settings.SettingsUpdateRequest(reference_ce_avg=D("100"), reference_pe_avg=D("95"))
    async with h.engine._lock:
        task = asyncio.create_task(settings.update_settings(request, persist_db=False))
        await asyncio.sleep(0)
        assert not task.done()
    result = await task
    assert result["status"] == "SUCCESS"


async def test_settings_failure_after_save_locks_entries(clean_db, monkeypatch):
    from fastapi import HTTPException
    from src.api.routes import settings, strikes
    from src.engine import registry
    from tests.unit.test_engine_e2e import Harness, trading_day

    h = Harness(trading_day())
    monkeypatch.setattr(registry, "engine", h.engine)
    monkeypatch.setattr(strikes, "pool_config", selector((0,)).config)
    monkeypatch.setattr(settings, "current_settings", dict(settings.current_settings))
    monkeypatch.setattr(strikes, "current_settings", settings.current_settings)

    async def fail_application(params, lock_held=False):
        raise RuntimeError("runtime application failed")

    monkeypatch.setattr(h.engine, "apply_live_params", fail_application)
    request = settings.SettingsUpdateRequest(reference_ce_avg=D("101"), reference_pe_avg=D("95"))
    with pytest.raises(HTTPException) as exc:
        await settings.update_settings(request, persist_db=False)
    assert exc.value.status_code == 500 and "were saved" in exc.value.detail
    assert settings.current_settings["reference_ce_avg"] == 101
    assert h.engine._manual_entry_lock


async def test_incompatible_legacy_pool_is_rejected_before_settings_commit(clean_db, monkeypatch):
    from fastapi import HTTPException
    from src.api.routes import settings, strikes
    from src.engine import registry
    from src.storage.repository import SettingsRepository
    from src.storage.session import AsyncSessionLocal
    from tests.unit.test_engine_e2e import Harness, trading_day

    h = Harness(trading_day())
    monkeypatch.setattr(registry, "engine", h.engine)
    monkeypatch.setattr(strikes, "pool_config", StrikePoolConfig.default())
    monkeypatch.setattr(settings, "current_settings", dict(settings.current_settings, strike_step=50))
    monkeypatch.setattr(strikes, "current_settings", settings.current_settings)
    previous = dict(settings.current_settings)
    request = settings.SettingsUpdateRequest(reference_ce_avg=D("101"), reference_pe_avg=D("95"))

    with pytest.raises(HTTPException) as exc:
        await settings.update_settings(request)

    assert exc.value.status_code == 422
    assert "matching CE/PE offsets" in str(exc.value.detail)
    assert settings.current_settings == previous
    assert not h.engine._manual_entry_lock
    async with AsyncSessionLocal() as session:
        assert await SettingsRepository.get_latest_version(session) is None


async def test_concurrent_settings_and_pool_updates_share_lock(clean_db, monkeypatch, tmp_path):
    import asyncio
    from src.api.routes import settings, strikes
    from src.engine import registry
    from tests.unit.test_engine_e2e import Harness, trading_day

    h = Harness(trading_day())
    cfg = selector((0,)).config
    cfg.ce_default_average = cfg.pe_default_average = D("100")
    monkeypatch.setattr(registry, "engine", h.engine)
    monkeypatch.setattr(strikes, "pool_config", cfg)
    monkeypatch.setattr(strikes, "POOL_FILE", tmp_path / "pool.json")
    monkeypatch.setattr(settings, "current_settings", dict(settings.current_settings, strike_step=50))
    monkeypatch.setattr(strikes, "current_settings", settings.current_settings)
    request = settings.SettingsUpdateRequest(reference_ce_avg=D("101"), reference_pe_avg=D("95"))
    pool_request = strikes.StrikePoolIn(**strikes._to_dict(cfg))
    async with h.engine._lock:
        settings_task = asyncio.create_task(settings.update_settings(request, persist_db=False))
        await asyncio.sleep(0)
        pool_task = asyncio.create_task(strikes.update_strike_pool(pool_request))
        await asyncio.sleep(0)
        assert not settings_task.done() and not pool_task.done()
    settings_result, pool_result = await asyncio.gather(settings_task, pool_task)
    assert settings_result["status"] == "SUCCESS" and pool_result["status"] == "SUCCESS"
    assert strikes.pool_config.strategy_version == "paired_v1"


def test_strict_above_average_required():
    sel = selector((0,), confirm_ticks=1)
    assert not poll(sel, 0, 26000, 139, 130, (120, 150))
    signal = poll(sel, 1, 26000, 140, 129, (120, 150))
    assert signal.symbol == "NIFTY26000CE"


@pytest.mark.parametrize("side,spot,opens,first,second", [
    (Side.CE, 26000, (100, 90), (110, 85), (111, 85)),
    (Side.PE, 25980, (154.25, 132.40), (140, "144.90"), (140, 150)),
])
def test_client_examples_require_above_open_and_average(side, spot, opens, first, second):
    sel = selector((0,), confirm_ticks=1)
    average = D("110") if side == Side.CE else D("144.90")
    for slot in sel.slots:
        slot.average = average
    assert not poll(sel, 0, spot, *first, opens)
    signal = poll(sel, 1, spot, *second, opens)
    assert signal is not None and signal.instrument_side == side


def test_client_example_c_rejects_below_open_and_accepts_above_open():
    sel = selector((0,), confirm_ticks=1)
    for slot in sel.slots:
        slot.average = D("155.00")
    assert not poll(sel, 0, 26000, "140", "120", ("154.25", "132.40"))
    assert sel._status["NIFTY26000CE"] == "Waiting for candidate above open and average"
    sig = poll(sel, 1, 26000, "160", "120", ("154.25", "132.40"))
    assert sig is not None and sig.symbol == "NIFTY26000CE"


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D("-Infinity"), D("0"), D("-1"), "bad", "123"])
def test_invalid_quote_fails_closed_and_resets_confirmations(bad):
    sel = selector((0,), confirm_ticks=2)
    assert not poll(sel, 0, 26000, 140, 130, (120, 150))
    quotes = {s.symbol: Quote(s.symbol, D(141), open=D(120), observed_at=T(1)) for s in sel.slots}
    quotes[sel.config.ce_slots[0].symbol].ltp = bad
    assert not sel.evaluate_batch(Quote("spot", D(26000), observed_at=T(1)), quotes, T(1), 3)
    assert not poll(sel, 2, 26000, 142, 129, (120, 150))


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D("0"), D("-1"), "bad"])
def test_invalid_open_blocks_and_invalid_dispatch_quote_is_rejected(bad):
    sel = selector((0,), confirm_ticks=1)
    signal = poll(sel, 0, 26000, 140, 130, (120, 150))
    assert signal is not None
    spot = Quote("spot", D(26000), observed_at=T(1))
    ce = Quote("NIFTY26000CE", D(140), open=bad, observed_at=T(1))
    pe = Quote("NIFTY26000PE", D(130), open=D(150), observed_at=T(1))
    ok, _ = sel.validate_claim(signal, spot, {ce.symbol: ce, pe.symbol: pe}, T(1), 3)
    assert not ok
    sel.on_entry_rejected(signal.symbol)
    assert not sel.evaluate_batch(spot, {ce.symbol: ce, pe.symbol: pe}, T(1), 3)


def test_rejection_resets_confirmations_and_allows_fresh_retry():
    sel = selector((0,))
    for sec, price in enumerate([140, 142]):
        signal = poll(sel, sec, 26000, price, 130 - sec, (120, 150))
    assert signal is not None
    sel.on_entry_rejected(signal.symbol)
    assert not poll(sel, 3, 26000, 143, 126, (120, 150))
    assert poll(sel, 4, 26000, 144, 125, (120, 150)).symbol == signal.symbol


def test_atm_priority_when_all_pairs_qualify_in_same_cycle():
    sel = selector()
    for sec, price in enumerate([138, 140, 142]):
        signal = poll(sel, sec, 26000, price, 130 - sec, (120, 150))
    assert signal.symbol == "NIFTY26000CE"


def test_outer_level_cross_and_return_does_not_abort_side():
    sel = selector()
    assert not poll(sel, 0, 26100, 138, 130, (120, 150))
    assert not poll(sel, 1, 26000, 140, 129, (120, 150))
    assert poll(sel, 2, 26000, 142, 128, (120, 150)) is not None
    assert not sel.aborted_sides


def test_direction_reversal_requires_fresh_opposite_confirmations_before_entry():
    sel = selector((0,))
    assert not poll(sel, 0, 26000, 140, 130, (120, 105))
    assert not poll(sel, 1, 25980, 119, 140, (120, 105))
    signal = poll(sel, 2, 25980, 118, 142, (120, 105))
    assert signal.symbol == "NIFTY26000PE"


def test_concurrent_claims_allow_exactly_one_winner():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from src.core.race_arbiter import ExecutionSignal

    arbiter = RaceArbiter()
    barrier = Barrier(8)

    def claim(index):
        signal = ExecutionSignal(Side.CE, f"CALL{index}", D("139"), "09:15:00", "test")
        barrier.wait()
        return arbiter.claim_sync(signal)

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(claim, range(8)))
    assert sum(outcomes) == 1 and arbiter.is_sealed


async def test_pool_persistence_failure_keeps_active_selector(clean_db):
    from tests.unit.test_window_reference import later_window
    h = later_window()
    await h.engine.initialize()
    await h.at(10, 0)
    previous = h.engine.selector
    previous_symbols = set(h.engine.ctx.slot_insts)
    config = selector((0,)).config

    async def fail_publish():
        raise RuntimeError("injected persistence failure")

    with pytest.raises(RuntimeError, match="persistence failure"):
        await h.engine.apply_strike_pool(config, publish=fail_publish)
    assert h.engine.selector is previous
    assert set(h.engine.ctx.slot_insts) == previous_symbols
    assert h.engine.ctx.window_reference == D("25017")


async def test_manual_window_reference_updates_engine_and_db(clean_db, monkeypatch, tmp_path):
    from src.api.routes import strikes
    from src.storage.models import TradingWindowState
    from src.storage.session import AsyncSessionLocal
    from tests.unit.test_window_reference import later_window

    h = later_window()
    await h.engine.initialize()
    await h.at(10, 0)
    assert h.engine.ctx.window_reference == D("25017")

    monkeypatch.setattr(strikes, "POOL_FILE", tmp_path / "pool.json")
    monkeypatch.setattr(strikes, "get_engine", lambda: h.engine)
    monkeypatch.setattr(strikes, "current_settings", dict(strikes.current_settings, strike_step=50))

    cfg = selector((0,)).config
    cfg.ce_default_average = cfg.pe_default_average = D("100")
    body = strikes._to_dict(cfg)
    body["window_reference"] = "25050"
    res = await strikes.update_strike_pool(strikes.StrikePoolIn(**body))
    assert res["status"] == "SUCCESS"
    assert h.engine.ctx.window_reference == D("25050")
    assert h.state["window_reference"] == 25050.0
    assert h.engine.selector.window_reference == D("25050")
    assert "NIFTY25050CE" in h.engine.ctx.slot_insts

    async with AsyncSessionLocal() as db:
        row = await db.get(TradingWindowState, h.engine._window_key())
        assert row is not None and row.reference == D("25050")


def test_stale_initial_open_refreshes_when_broker_updates_open():
    sel = selector((0,), confirm_ticks=2)
    for slot in sel.slots:
        slot.average = D("71.10")

    # Tick 0: broker initially sends stale open=57 for PE and PE qualifies (72 > 57 & > 71.10)
    assert poll(sel, 0, 25950, 47, 72, opens=(70, 57)) is None
    assert sel.opens["NIFTY26000PE"] == D("57")
    assert sel.legs["NIFTY26000PE"].count == 1

    # Tick 1: broker rolls over official open to 105 (> avg 71.10); must refresh open and reset legs
    assert poll(sel, 1, 25950, 46, 73, opens=(70, 105)) is None
    assert sel.opens["NIFTY26000PE"] == D("105")
    assert sel.rows["NIFTY26000PE"]["open"] == 105.0
    assert sel.legs["NIFTY26000PE"].count == 0
    assert sel._status["NIFTY26000PE"] == "Skipped: candidate average <= open"

    # Also validate_claim rejects if broker open changes between signal evaluation and dispatch
    sel2 = selector((0,), confirm_ticks=1)
    sig = poll(sel2, 2, 26020, 145, 90, opens=(120, 110))
    assert sig is not None
    spot = Quote("spot", D("26020"), observed_at=T(2))
    ce = Quote("NIFTY26000CE", D("145"), open=D("150"), observed_at=T(2))
    pe = Quote("NIFTY26000PE", D("90"), open=D("110"), observed_at=T(2))
    ok, reason = sel2.validate_claim(sig, spot, {ce.symbol: ce, pe.symbol: pe}, T(2), 3)
    assert not ok and "open updated" in reason.lower()


def test_direction_flip_after_trade_entry_does_not_clear_displayed_open_and_ltp():
    sel = selector((0,), confirm_ticks=1)
    sig = poll(sel, 0, 25950, 80, 145, opens=(100, 120))
    assert sig is not None and sig.symbol == "NIFTY26000PE"

    # Simulate spot reversing across window reference while the PE position is open
    sel.on_spot_tick(D("26010"))
    snap = sel.snapshot()
    pe_row = snap["pe"][0]
    ce_row = snap["ce"][0]
    assert pe_row["open"] == 120.0 and pe_row["ltp"] == 145.0
    assert ce_row["open"] == 100.0 and ce_row["ltp"] == 80.0
    assert pe_row["is_winner"] is True

    # refresh_display_quotes also populates Condition 1 / Condition 2 / Above open / Crossed after restart
    sel2 = selector((0,), confirm_ticks=2)
    sel2.on_spot_tick(D("25950"))  # BEARISH
    quotes2 = {
        "NIFTY26000CE": Quote("NIFTY26000CE", D("47.35"), open=D("70.00"), observed_at=T(0)),
        "NIFTY26000PE": Quote("NIFTY26000PE", D("150.00"), open=D("57.00"), observed_at=T(0)),
    }
    sel2.refresh_display_quotes(quotes2)
    snap2 = sel2.snapshot()
    assert snap2["pe"][0]["cond1_open_vs_avg"] is True
    assert snap2["pe"][0]["cond2_ltp_vs_avg"] is True
    assert snap2["pe"][0]["candidate_above_open"] is True
    assert snap2["pe"][0]["crossed_average"] is True
    assert snap2["ce"][0]["cond1_open_vs_avg"] is True
    assert snap2["ce"][0]["cond2_ltp_vs_avg"] is True
