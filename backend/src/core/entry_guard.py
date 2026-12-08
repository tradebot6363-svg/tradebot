"""
src/core/entry_guard.py
No back-to-back (consecutive) entries.

Rules enforced (all must pass for a new entry to be allowed):
  1. No entry while an earlier entry order is still pending or a position is open.
  2. trades_today < max_trades_per_day              (default 1 -> one entry per day).
  3. If more than one trade/day is ever enabled, a minimum gap since the last
     EXIT must have elapsed (min_gap_seconds_between_entries).
  4. After an exit the same signal may not immediately re-fire: the selector must
     first see the setup go "not qualified" (re-arm) -- see MultiStrikeSelector.

The guard is plain in-memory state, but it can be re-seeded from the database /
broker after a restart (seed()), so restarting the bot at 09:17 after a trade
can NOT produce a second entry.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional, Tuple


class EntryState(str, Enum):
    IDLE = "IDLE"                      # free to enter (subject to the other rules)
    ENTRY_PENDING = "ENTRY_PENDING"    # order submitted, not yet filled
    POSITION_OPEN = "POSITION_OPEN"    # filled, position live


@dataclass
class GuardDecision:
    allowed: bool
    reason: str = ""


class EntryGuard:
    def __init__(
        self,
        max_trades_per_day: Optional[int] = 1,
        min_gap_seconds_between_entries: int = 0,
        one_trade_per_window: bool = False,
    ):
        if max_trades_per_day is not None and max_trades_per_day < 1:
            raise ValueError("max_trades_per_day must be >= 1")
        self.max_trades_per_day = max_trades_per_day
        self.min_gap_seconds = max(0, int(min_gap_seconds_between_entries))
        self.one_trade_per_window = one_trade_per_window or (max_trades_per_day is None)
        self.state = EntryState.IDLE
        self.trades_today = 0
        self.window_traded = False
        self.last_exit_at: Optional[datetime] = None

    # ---- decision -------------------------------------------------------
    def can_enter(self, now: datetime) -> GuardDecision:
        if self.state == EntryState.ENTRY_PENDING:
            return GuardDecision(False, "Entry order already pending")
        if self.state == EntryState.POSITION_OPEN:
            return GuardDecision(False, "Position already open")
        if self.one_trade_per_window and self.window_traded:
            return GuardDecision(False, "Current trigger window already traded (max 1 trade per window)")
        if self.max_trades_per_day is not None and self.trades_today >= self.max_trades_per_day:
            return GuardDecision(
                False, f"Max trades per day reached ({self.trades_today}/{self.max_trades_per_day})"
            )
        if self.last_exit_at is not None and self.min_gap_seconds > 0:
            elapsed = (now - self.last_exit_at).total_seconds()
            if elapsed < self.min_gap_seconds:
                return GuardDecision(
                    False, f"Cooldown after exit: {int(self.min_gap_seconds - elapsed)}s remaining"
                )
        return GuardDecision(True)

    @property
    def more_trades_allowed(self) -> bool:
        if self.one_trade_per_window and self.window_traded:
            return False
        if self.max_trades_per_day is None:
            return True
        return self.trades_today < self.max_trades_per_day

    # ---- lifecycle events ----------------------------------------------
    def on_entry_submitted(self) -> None:
        """Count the trade and mark the active window as consumed the moment the order is sent."""
        self.trades_today += 1
        self.window_traded = True
        self.state = EntryState.ENTRY_PENDING

    def on_entry_filled(self) -> None:
        self.state = EntryState.POSITION_OPEN

    def on_entry_rejected(self) -> None:
        """Broker definitively refused the order (nothing exists at the broker): refund the window trade."""
        if self.state != EntryState.ENTRY_PENDING:
            return
        self.trades_today = max(0, self.trades_today - 1)
        self.window_traded = False
        self.state = EntryState.IDLE

    def on_entry_unfilled(self) -> None:
        """Entry cancelled/expired without a fill at window end. The window remains consumed."""
        self.window_traded = True
        self.state = EntryState.IDLE

    def on_position_closed(self, now: datetime) -> None:
        self.state = EntryState.IDLE
        self.last_exit_at = now

    def on_window_replaced(self) -> None:
        """Allow up to 1 trade in a newly configured non-overlapping replacement window (only when flat)."""
        if self.state == EntryState.IDLE:
            self.window_traded = False

    # ---- restart recovery ------------------------------------------------
    def seed(
        self,
        trades_today: int,
        position_open: bool = False,
        entry_pending: bool = False,
        last_exit_at: Optional[datetime] = None,
        window_traded: Optional[bool] = None,
    ) -> None:
        """
        Rebuild state after a restart from the DB (ENTRY orders for today / current window)
        and the broker (open position / open entry order).
        """
        self.trades_today = max(0, int(trades_today))
        self.last_exit_at = last_exit_at
        if window_traded is not None:
            self.window_traded = bool(window_traded)
        elif self.max_trades_per_day is not None and self.trades_today >= self.max_trades_per_day:
            self.window_traded = True
        else:
            self.window_traded = False
        if position_open:
            self.state = EntryState.POSITION_OPEN
        elif entry_pending:
            self.state = EntryState.ENTRY_PENDING
        else:
            self.state = EntryState.IDLE

    def reset_for_new_day(self) -> None:
        self.state = EntryState.IDLE
        self.trades_today = 0
        self.window_traded = False
        self.last_exit_at = None
