"""Replaces the missing test_window.py / test_race_arbiter.py sources (only .pyc were shipped)."""
from decimal import Decimal
from src.core.conditions import InstrumentSide, ConditionEngine, OppositeAction
from src.core.bias import BiasDirection
from src.core.race_arbiter import RaceArbiter, ExecutionSignal

def sig(sym="X"):
    return ExecutionSignal(InstrumentSide.CE, sym, Decimal("100"), "t", "r")

def test_window_honours_seconds():
    a = RaceArbiter("09:15", "09:20")
    assert a.is_within_window("09:14:59") is False
    assert a.is_within_window("09:15:00") is True
    assert a.is_within_window("09:20:00") is False
    assert a.is_within_window("09:20:01") is False      # was True before the fix
    assert a.is_within_window("09:20:59") is False
    assert a.is_within_window("09:19") is True           # HH:MM form still works

def test_single_winner_and_reopen():
    a = RaceArbiter()
    assert a.claim_sync(sig("A")) is True
    assert a.claim_sync(sig("B")) is False
    a.reopen()
    assert a.claim_sync(sig("B")) is True

def test_neutral_bias_never_triggers_even_with_opposite_enabled():
    for side in (InstrumentSide.CE, InstrumentSide.PE):
        e = ConditionEngine(side, Decimal("100"), OppositeAction.BUY_OPPOSITE)
        e.set_open_price(Decimal("90"))
        for p in ("95", "96", "97"):
            assert e.evaluate_tick(Decimal(p), BiasDirection.NEUTRAL).is_triggered is False
