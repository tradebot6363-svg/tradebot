"""
tests/unit/test_dynamic_parameters.py
Comprehensive unit tests for:
1. 24/7 anytime parameter edits.
2. Dynamic trading trigger window configuration.
3. Dynamic multi-market & multi-underlying strike step resolution.
"""
from decimal import Decimal
from datetime import datetime, date
from src.data.strike_resolver import StrikeResolver
from src.brokers.models import InstrumentInfo
from src.core.race_arbiter import RaceArbiter
from src.api.routes.settings import is_input_window_open, current_settings

def test_anytime_parameter_edit_window():
    """Verify that parameters can now be updated at any time without 07:30-08:00 AM lock restriction."""
    assert is_input_window_open() is True

def test_dynamic_strike_step_resolution_for_indices():
    """Verify that StrikeResolver correctly handles step sizes for NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY."""
    # NIFTY step 50
    assert StrikeResolver.calculate_atm_strike(Decimal("25424"), step=50) == 25400
    assert StrikeResolver.calculate_atm_strike(Decimal("25426"), step=50) == 25450
    assert StrikeResolver.get_default_step("NIFTY") == 50

    # BANKNIFTY step 100
    assert StrikeResolver.calculate_atm_strike(Decimal("52349"), step=100) == 52300
    assert StrikeResolver.calculate_atm_strike(Decimal("52351"), step=100) == 52400
    assert StrikeResolver.get_default_step("BANKNIFTY") == 100

    # FINNIFTY step 50
    assert StrikeResolver.get_default_step("FINNIFTY") == 50
    # MIDCPNIFTY step 25
    assert StrikeResolver.calculate_atm_strike(Decimal("13210"), step=25) == 13200
    assert StrikeResolver.calculate_atm_strike(Decimal("13215"), step=25) == 13225
    assert StrikeResolver.get_default_step("MIDCPNIFTY") == 25

def test_banknifty_contract_resolution():
    """Verify that contract resolution works for non-Nifty underlyings like BANKNIFTY."""
    today = date(2026, 11, 12)
    instruments = [
        InstrumentInfo(
            instrument_token=201,
            exchange_token=201,
            tradingsymbol="BANKNIFTY26NOV52400CE",
            name="BANKNIFTY",
            last_price=Decimal("450.0"),
            expiry=datetime(2026, 11, 26),
            strike=Decimal("52400"),
            tick_size=Decimal("0.05"),
            lot_size=15,
            instrument_type="CE",
            segment="NFO",
            exchange="NFO"
        ),
        InstrumentInfo(
            instrument_token=202,
            exchange_token=202,
            tradingsymbol="BANKNIFTY26NOV52400PE",
            name="BANKNIFTY",
            last_price=Decimal("380.0"),
            expiry=datetime(2026, 11, 26),
            strike=Decimal("52400"),
            tick_size=Decimal("0.05"),
            lot_size=15,
            instrument_type="PE",
            segment="NFO",
            exchange="NFO"
        )
    ]

    ce, pe = StrikeResolver.resolve_contracts(
        instruments=instruments,
        underlying="BANKNIFTY",
        spot_price=Decimal("52380"),
        strike_rule="ATM",
        today_date=today
    )

    assert ce is not None
    assert pe is not None
    assert ce.tradingsymbol == "BANKNIFTY26NOV52400CE"
    assert pe.tradingsymbol == "BANKNIFTY26NOV52400PE"

def test_dynamic_race_arbiter_window():
    """Verify that RaceArbiter allows configuring custom trading windows."""
    arbiter = RaceArbiter(window_start="09:30", window_end="10:00")
    assert arbiter.window_start == "09:30"
    assert arbiter.window_end == "10:00"

    assert arbiter.is_within_window("09:29:59") is False
    assert arbiter.is_within_window("09:30:00") is True
    assert arbiter.is_within_window("09:45:12") is True
    assert arbiter.is_within_window("10:00:00") is False
    assert arbiter.is_within_window("10:01:00") is False

    # Dynamically change window
    arbiter.set_window("10:15", "11:00")
    assert arbiter.is_within_window("10:20:00") is True
    assert arbiter.is_within_window("09:35:00") is False

def test_race_arbiter_rejects_invalid_dynamic_window():
    arbiter = RaceArbiter(window_start="09:15", window_end="09:20")
    try:
        arbiter.set_window("10:00", "09:59")
        assert False, "expected invalid window to be rejected"
    except ValueError:
        pass
    try:
        arbiter.set_window("25:00", "26:00")
        assert False, "expected invalid time to be rejected"
    except ValueError:
        pass
    assert arbiter.window_start == "09:15"
    assert arbiter.window_end == "09:20"

async def test_settings_api_update_and_get():
    """Verify update_settings API accepts custom underlying, exchange, and window times."""
    from src.api.routes.settings import update_settings, get_current_settings, SettingsUpdateRequest

    req = SettingsUpdateRequest(
        reference_spot=Decimal("52500"),
        reference_ce_avg=Decimal("350"),
        reference_pe_avg=Decimal("320"),
        lots=2,
        stop_loss_points=Decimal("30"),
        target_points=Decimal("60"),
        exchange="NFO",
        underlying="BANKNIFTY",
        strike_rule="ATM",
        strike_step=100,
        trigger_window_start="09:30",
        trigger_window_end="10:15"
    )
    res = await update_settings(req, persist_db=False)
    assert res["status"] == "SUCCESS"
    assert res["settings"]["underlying"] == "BANKNIFTY"
    assert res["settings"]["trigger_window_start"] == "09:30"
    assert res["settings"]["trigger_window_end"] == "10:15"

    omitted_window = SettingsUpdateRequest(
        reference_ce_avg=Decimal("350"),
        reference_pe_avg=Decimal("320"),
        lots=2,
        stop_loss_points=Decimal("30"),
        target_points=Decimal("60"),
        underlying="BANKNIFTY",
        strike_step=100,
    )
    unchanged = await update_settings(omitted_window, persist_db=False)
    assert unchanged["settings"]["trigger_window_start"] == "09:30"
    assert unchanged["settings"]["trigger_window_end"] == "10:15"

    curr = await get_current_settings()
    assert curr["settings"]["underlying"] == "BANKNIFTY"
    assert curr["settings"]["strike_step"] == 100
    assert curr["input_window_open"] is True


async def test_settings_api_applies_changed_window_to_running_engine(monkeypatch):
    from src.api.routes.settings import update_settings, SettingsUpdateRequest
    from src.engine import registry

    original_settings = dict(current_settings)
    calls = []

    class RunningEngine:
        async def update_trigger_window(self, start, end, on_commit=None):
            calls.append((start, end))
            await on_commit()
            return True

    monkeypatch.setattr(registry, "engine", RunningEngine())
    req = SettingsUpdateRequest(
        reference_ce_avg=Decimal("100"),
        reference_pe_avg=Decimal("95"),
        lots=1,
        stop_loss_points=Decimal("20"),
        target_points=Decimal("40"),
        trigger_window_start="11:00",
        trigger_window_end="11:10",
    )
    try:
        result = await update_settings(req, persist_db=False)
        assert calls == [("11:00", "11:10")]
        assert "applied to the active session" in result["message"]
        assert current_settings["trigger_window_start"] == "11:00"
    finally:
        current_settings.clear()
        current_settings.update(original_settings)
        from src.api.routes import strikes
        strikes.sync_defaults_from_settings()


async def test_settings_api_rejects_window_outside_market_hours_or_option_a():
    import pytest
    from fastapi import HTTPException
    from src.api.routes.settings import update_settings, SettingsUpdateRequest
    from src.engine import registry
    from src.engine.trading_engine import TriggerWindowValidationError

    bad_early = SettingsUpdateRequest(
        reference_ce_avg=Decimal("100"),
        reference_pe_avg=Decimal("95"),
        trigger_window_start="09:10",
        trigger_window_end="09:20",
    )
    with pytest.raises(HTTPException) as exc1:
        await update_settings(bad_early, persist_db=False)
    assert exc1.value.status_code == 422

    bad_late = SettingsUpdateRequest(
        reference_ce_avg=Decimal("100"),
        reference_pe_avg=Decimal("95"),
        trigger_window_start="15:00",
        trigger_window_end="15:20",
    )
    with pytest.raises(HTTPException) as exc2:
        await update_settings(bad_late, persist_db=False)
    assert exc2.value.status_code == 422

    class ValidatingEngine:
        async def update_trigger_window(self, start, end, on_commit=None):
            raise TriggerWindowValidationError("Replacement window must start after current time")

    orig_engine = getattr(registry, "engine", None)
    registry.engine = ValidatingEngine()
    try:
        req = SettingsUpdateRequest(
            reference_ce_avg=Decimal("100"),
            reference_pe_avg=Decimal("95"),
            trigger_window_start="10:00",
            trigger_window_end="10:30",
        )
        with pytest.raises(HTTPException) as exc3:
            await update_settings(req, persist_db=False)
        assert exc3.value.status_code == 422
        assert "after current time" in exc3.value.detail
    finally:
        registry.engine = orig_engine
