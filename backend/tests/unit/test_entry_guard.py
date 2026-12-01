from datetime import datetime, timedelta
import pytest
from src.core.entry_guard import EntryGuard, EntryState

NOW = datetime(2026, 11, 23, 9, 16, 0)

def test_blocks_while_pending_or_open():
    g = EntryGuard(max_trades_per_day=5)
    assert g.can_enter(NOW).allowed
    g.on_entry_submitted();  assert not g.can_enter(NOW).allowed
    g.on_entry_filled();     assert not g.can_enter(NOW).allowed
    g.on_position_closed(NOW); assert g.can_enter(NOW + timedelta(seconds=1)).allowed

def test_daily_cap_counts_unfilled_entries_too():
    g = EntryGuard(max_trades_per_day=1)
    g.on_entry_submitted(); g.on_entry_unfilled()
    d = g.can_enter(NOW)
    assert not d.allowed and "Max trades" in d.reason

def test_cooldown_after_exit():
    g = EntryGuard(max_trades_per_day=3, min_gap_seconds_between_entries=60)
    g.on_entry_submitted(); g.on_entry_filled(); g.on_position_closed(NOW)
    assert not g.can_enter(NOW + timedelta(seconds=30)).allowed
    assert g.can_enter(NOW + timedelta(seconds=61)).allowed

def test_seed_after_restart():
    g = EntryGuard(1); g.seed(trades_today=1)
    assert not g.can_enter(NOW).allowed
    g = EntryGuard(3); g.seed(trades_today=1, position_open=True)
    assert g.state == EntryState.POSITION_OPEN and not g.can_enter(NOW).allowed

def test_invalid_config():
    with pytest.raises(ValueError):
        EntryGuard(0)
