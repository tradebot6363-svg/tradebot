"""
src/core/multi_strike.py
Client requirement: "Automated Multi-Strike Selection & Directional Execution".

  * Capture the session open price (e.g. 25,000).
  * A configurable number of CE and PE strike slots (1–20 per side).
  * Instead of one ATM strike, monitor the whole pool (up to 6 contracts).
  * Page 2 decision matrix: bullish CE uses Open Above + Average Above; opposite PE confirms Open Below + Average Below.
  * Page 2 decision matrix: bearish PE uses Open Above + Average Above; opposite CE confirms Open Below + Average Below.
  * NOTE: PDF section 2 narrative conflicts with the page 2 bearish-PE matrix; see MERGE_AND_VALIDATION_REPORT.md.
  * First strike that is confirmed wins the single execution token (RaceArbiter),
    and the EntryGuard prevents any consecutive / duplicate entry.

Each strike slot re-uses the existing, tested ConditionEngine:
    Cond 1: option's session-open price  vs  its Average
    Cond 2: option's live LTP            vs  its Average
    both must hold for N consecutive ticks (default 2).

Strike buttons are expressed as POINT OFFSETS from the session open, e.g. open 25,000:
    CE +250 -> 25,250     CE +500 -> 25,500
    PE  -50 -> 24,950     PE  -100 -> 24,900
and are rounded to the contract step (50 for Nifty).
"""
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from src.core.bias import BiasDirection
from src.core.conditions import (
    ConditionEngine, ConditionState, InstrumentSide, OppositeAction,
)
from src.core.entry_guard import EntryGuard
from src.core.race_arbiter import ExecutionSignal, RaceArbiter
from src.data.strike_resolver import StrikeResolver

MIN_SLOTS_PER_SIDE = 1
MAX_SLOTS_PER_SIDE = 20


# --------------------------------------------------------------------------
# Configuration (what the dynamic dashboard strike slots edit)
# --------------------------------------------------------------------------
@dataclass
class StrikeSlot:
    side: InstrumentSide
    offset_points: int                       # signed distance from session open
    average: Optional[Decimal] = None        # this strike's own premium average (None -> side default)
    enabled: bool = True

    # ---- filled in by resolve at session start ----
    strike: Optional[int] = None
    symbol: Optional[str] = None
    instrument_token: Optional[int] = None
    resolved: bool = False


@dataclass
class StrikePoolConfig:
    ce_slots: List[StrikeSlot]
    pe_slots: List[StrikeSlot]
    ce_default_average: Decimal = Decimal("0")
    pe_default_average: Decimal = Decimal("0")
    direction_deadband_points: Decimal = Decimal("0")   # |spot-open| must exceed this to call UP/DOWN
    opposite_action: OppositeAction = OppositeAction.SKIP
    confirm_ticks: int = 2
    # PDF page 2 decision matrix: the traded side and at least one opposite-side
    # strike must each satisfy their conditions for confirm_ticks consecutive ticks.
    dual_confirmation: bool = True
    opposite_confirmation_max_age_seconds: Decimal = Decimal("10.0")

    strategy_version: str = "legacy"

    @staticmethod
    def default(ce_avg: Decimal = Decimal("100"), pe_avg: Decimal = Decimal("95")) -> "StrikePoolConfig":
        return StrikePoolConfig(
            ce_slots=[StrikeSlot(InstrumentSide.CE, o) for o in (50, 100, 250)],
            pe_slots=[StrikeSlot(InstrumentSide.PE, o) for o in (-50, -100, -250)],
            ce_default_average=ce_avg,
            pe_default_average=pe_avg,
        )

    def validate(self, step: int = 50) -> Tuple[List[str], List[str]]:
        """Returns (errors, warnings). Errors must block saving; warnings are advisory."""
        errors: List[str] = []
        warnings: List[str] = []

        for label, slots in (("CE", self.ce_slots), ("PE", self.pe_slots)):
            if not MIN_SLOTS_PER_SIDE <= len(slots) <= MAX_SLOTS_PER_SIDE:
                errors.append(
                    f"{label} must contain between {MIN_SLOTS_PER_SIDE} and "
                    f"{MAX_SLOTS_PER_SIDE} strike slots"
                )
        if self.confirm_ticks < 1:
            errors.append("confirm_ticks must be >= 1")
        if not self.dual_confirmation:
            errors.append("dual_confirmation must be enabled for the directional decision matrix")
        if self.opposite_confirmation_max_age_seconds <= 0:
            errors.append("opposite_confirmation_max_age_seconds must be > 0")
        if self.opposite_action == OppositeAction.SELL:
            errors.append("opposite_action SELL is not supported (BUY_ONLY strategy)")
        if self.direction_deadband_points < 0:
            errors.append("direction_deadband_points must be >= 0")

        for label, slots, default_avg in (
            ("CE", self.ce_slots, self.ce_default_average),
            ("PE", self.pe_slots, self.pe_default_average),
        ):
            seen = set()
            for i, s in enumerate(slots, 1):
                if s.side.value != label:
                    errors.append(f"{label} button {i} has wrong side {s.side.value}")
                if not s.enabled:
                    continue
                if step <= 0:
                    errors.append("strike_step must be > 0")
                elif s.offset_points % step != 0:
                    errors.append(
                        f"{label} slot {i}: offset {s.offset_points} must be a multiple "
                        f"of the configured strike step ({step})"
                    )
                if s.offset_points in seen:
                    errors.append(f"{label} button {i}: duplicate offset {s.offset_points}")
                seen.add(s.offset_points)
                avg = s.average if s.average is not None else default_avg
                if avg is None or not avg.is_finite() or avg <= 0:
                    errors.append(f"{label} button {i}: Average must be > 0 (set the slot average or the {label} default)")
                if label == "CE" and s.offset_points < 0:
                    warnings.append(f"CE button {i}: offset {s.offset_points} is below the open (ITM) - spec describes upper-range CE strikes")
                if label == "PE" and s.offset_points > 0:
                    warnings.append(f"PE button {i}: offset +{s.offset_points} is above the open (ITM) - spec describes lower-range PE strikes")
            if not any(s.enabled for s in slots):
                warnings.append(f"All {label} slots are disabled: the {label} side will never trade")
        if self.dual_confirmation:
            if not any(s.enabled for s in self.ce_slots):
                errors.append("Dual confirmation requires at least one enabled CE slot")
            if not any(s.enabled for s in self.pe_slots):
                errors.append("Dual confirmation requires at least one enabled PE slot")
        if self.strategy_version == "paired_v1":
            warnings.clear()
            ce, pe = ({s.offset_points: s.average for s in slots if s.enabled}
                      for slots in (self.ce_slots, self.pe_slots))
            if ce != pe or 0 not in ce or any(a is None for a in ce.values()):
                errors.append("Enable matching CE/PE offsets including ATM with explicit shared positive averages")
            if not self.dual_confirmation:
                errors.append("Paired confirmation is required")
        elif self.strategy_version != "legacy":
            errors.append("Unknown strategy version")
        return errors, warnings


# --------------------------------------------------------------------------
# Selector
# --------------------------------------------------------------------------
class MultiStrikeSelector:
    def __init__(
        self,
        config: StrikePoolConfig,
        arbiter: RaceArbiter,
        guard: EntryGuard,
        underlying: str = "NIFTY",
        strike_step: int = 50,
    ):
        errors, _ = config.validate(strike_step)
        if errors:
            raise ValueError("; ".join(errors))
        self.config = config
        self.arbiter = arbiter
        self.guard = guard
        self.underlying = underlying
        self.strike_step = strike_step

        self.window_reference: Optional[Decimal] = None
        self.spot_ltp: Optional[Decimal] = None
        self._by_symbol: Dict[str, StrikeSlot] = {}
        self._engines: Dict[str, ConditionEngine] = {}
        self._states: Dict[str, ConditionState] = {}
        self._status: Dict[str, str] = {}
        self._armed: Dict[str, bool] = {}
        self._opposite_confirms: Dict[str, bool] = {}
        self._opposite_confirmation_counts: Dict[str, int] = {}
        self._opposite_confirmation_at: Dict[str, datetime] = {}
        self._condition_flags: Dict[str, Tuple[bool, bool]] = {}
        self._last_bias = BiasDirection.NEUTRAL
        self.winner_symbol: Optional[str] = None
        self.aborted_sides: set[InstrumentSide] = set()

    # ---- session start -----------------------------------------------------
    @property
    def slots(self) -> List[StrikeSlot]:
        return list(self.config.ce_slots) + list(self.config.pe_slots)

    def start_session(
        self,
        spot_open: Decimal,
        instruments: Optional[list] = None,
        today: Optional[date] = None,
    ) -> List[StrikeSlot]:
        """
        Called once at 09:15:00 with the captured market-open price.
        Resolves every enabled slot to a real contract and builds one ConditionEngine per slot.
        Averages are frozen here: they cannot be changed afterwards (no look-ahead tuning).
        """
        if spot_open is None or spot_open <= 0:
            raise ValueError("spot_open must be > 0")
        self.window_reference = Decimal(spot_open)
        self.spot_ltp = self.window_reference
        self.aborted_sides.clear()
        self._by_symbol.clear(); self._engines.clear(); self._states.clear()
        self._status.clear(); self._armed.clear(); self._opposite_confirms.clear()
        self._opposite_confirmation_counts.clear(); self._opposite_confirmation_at.clear()
        self._condition_flags.clear(); self._last_bias = BiasDirection.NEUTRAL
        self.winner_symbol = None

        nearest_expiry = self._nearest_expiry(instruments, today, self.underlying) if instruments else None

        for slot in self.slots:
            if not slot.enabled:
                continue
            slot.strike = StrikeResolver.calculate_atm_strike(
                self.window_reference + Decimal(slot.offset_points), self.strike_step
            )
            if instruments is not None:
                inst = self._find_contract(instruments, nearest_expiry, slot.strike, slot.side)
                if inst is None:
                    slot.symbol, slot.instrument_token, slot.resolved = None, None, False
                    continue
                slot.symbol, slot.instrument_token, slot.resolved = inst.tradingsymbol, inst.instrument_token, True
            else:   # offline / test mode
                slot.symbol = f"{self.underlying}{slot.strike}{slot.side.value}"
                slot.instrument_token, slot.resolved = None, True

            if slot.symbol in self._engines:      # two buttons rounded onto the same contract
                slot.resolved = False
                continue
            avg = slot.average if slot.average is not None else (
                self.config.ce_default_average if slot.side == InstrumentSide.CE else self.config.pe_default_average
            )
            self._by_symbol[slot.symbol] = slot
            self._engines[slot.symbol] = ConditionEngine(
                instrument_side=slot.side,
                user_average=Decimal(avg),
                opposite_action=self.config.opposite_action,
                required_confirmations=self.config.confirm_ticks,
            )
            self._status[slot.symbol] = "WAITING OPEN"
            self._armed[slot.symbol] = True
        return self.slots

    @staticmethod
    def _nearest_expiry(instruments: list, today: Optional[date], underlying: str = "NIFTY"):
        # Must be the nearest expiry OF THIS UNDERLYING (other indices expire on other days; using
        # the global minimum made every NIFTY strike unresolvable).
        today = today or date.today()
        exp = [i.expiry for i in instruments
               if i.expiry is not None and i.expiry.date() >= today
               and i.name and i.name.upper() == underlying.upper()
               and i.instrument_type in ("CE", "PE")]
        return min(exp) if exp else None

    def _find_contract(self, instruments, expiry, strike: int, side: InstrumentSide):
        if expiry is None:
            return None
        for inst in instruments:
            if (inst.name and inst.name.upper() == self.underlying.upper()
                    and inst.expiry == expiry
                    and inst.instrument_type == side.value
                    and inst.strike == Decimal(str(strike))):
                return inst
        return None

    # ---- live inputs ---------------------------------------------------------
    @property
    def spot_open(self) -> Optional[Decimal]:
        """Legacy selector baseline. The engine reports the official open separately."""
        return self.window_reference

    def direction(self, spot: Optional[Decimal] = None) -> BiasDirection:
        """Live market direction vs the captured session open."""
        spot = self.spot_ltp if spot is None else spot
        if self.window_reference is None or spot is None:
            return BiasDirection.NEUTRAL
        band = self.config.direction_deadband_points
        if spot > self.window_reference + band:
            return BiasDirection.BULLISH
        if spot < self.window_reference - band:
            return BiasDirection.BEARISH
        return BiasDirection.NEUTRAL

    def trigger_level(self, slot: StrikeSlot) -> Decimal:
        return self.window_reference + slot.offset_points

    def level_reached(self, slot: StrikeSlot) -> bool:
        level = self.trigger_level(slot)
        return self.spot_ltp >= level if slot.side == InstrumentSide.CE else self.spot_ltp <= level

    def on_spot_tick(self, spot: Decimal) -> BiasDirection:
        self.spot_ltp = Decimal(spot)
        bias = self.direction()
        for side, slots in ((InstrumentSide.CE, self.config.ce_slots), (InstrumentSide.PE, self.config.pe_slots)):
            levels = [self.trigger_level(slot) for slot in slots if slot.enabled]
            if not self.guard.window_traded and levels and (self.spot_ltp > max(levels) if side == InstrumentSide.CE else self.spot_ltp < min(levels)):
                self.aborted_sides.add(side)
        for symbol, slot in self._by_symbol.items():
            aligned = (bias == BiasDirection.BULLISH and slot.side == InstrumentSide.CE) or \
                      (bias == BiasDirection.BEARISH and slot.side == InstrumentSide.PE)
            if bias != self._last_bias or (aligned and not self.level_reached(slot)):
                self._engines[symbol].reset_confirmations()
        if bias != self._last_bias:
            self._opposite_confirms.clear()
            self._opposite_confirmation_counts.clear()
            self._opposite_confirmation_at.clear()
            self._last_bias = bias
        return bias

    def mark_feed_missing(self, symbols: List[str]) -> None:
        """Expose missing quotes and prevent stale slot state looking current in the UI."""
        for symbol in symbols:
            if symbol in self._status and self._status[symbol] not in ("LOCKED OUT", "QUALIFIED (TRIGGER WINNER)"):
                self._engines[symbol].reset_confirmations()
                self._states.pop(symbol, None)
                self._condition_flags.pop(symbol, None)
                self._opposite_confirmation_counts.pop(symbol, None)
                self._opposite_confirms.pop(symbol, None)
                self._opposite_confirmation_at.pop(symbol, None)
                self._status[symbol] = "WAITING FOR FRESH QUOTE"

    def on_option_open(self, symbol: str, open_price: Decimal) -> None:
        eng = self._engines.get(symbol)
        if eng is not None:
            eng.set_open_price(Decimal(open_price))
            self._status[symbol] = "TRACKING"

    def on_option_tick(self, symbol: str, ltp: Decimal, now: datetime) -> Optional[ExecutionSignal]:
        """
        Feed one option tick. Returns an ExecutionSignal ONLY for the single tick that
        wins the day's token; every other call returns None.
        """
        eng = self._engines.get(symbol)
        if eng is None:
            return None
        if not self.arbiter.is_within_window(now.strftime("%H:%M:%S")):
            self._status[symbol] = "OUTSIDE WINDOW"
            return None
        if self.winner_symbol is not None and not self.guard.more_trades_allowed:
            self._status[symbol] = "LOCKED OUT"
            return None

        bias = self.direction()
        slot = self._by_symbol[symbol]


        aligned = (bias == BiasDirection.BULLISH and slot.side == InstrumentSide.CE) or \
                  (bias == BiasDirection.BEARISH and slot.side == InstrumentSide.PE)
        if aligned and (slot.side in self.aborted_sides or not self.level_reached(slot)):
            self._status[symbol] = "SIDE ABORTED" if slot.side in self.aborted_sides else "WAITING FOR LEVEL"
            self._armed[symbol] = True
            eng.reset_confirmations()
            self._states.pop(symbol, None)
            self._condition_flags.pop(symbol, None)
            return None
        state = eng.evaluate_tick(Decimal(ltp), bias)
        self._states[symbol] = state
        if bias != BiasDirection.NEUTRAL and not aligned:
            # Opposite side confirms the matrix only; it is never an execution candidate.
            open_below = eng.open_price is not None and eng.open_price < eng.reference_price
            ltp_below = Decimal(ltp) < eng.user_average
            confirmed = open_below and ltp_below
            self._condition_flags[symbol] = (open_below, ltp_below)
            previous_confirmation = self._opposite_confirmation_at.get(symbol)
            if previous_confirmation is not None:
                age = (now - previous_confirmation).total_seconds()
                if age < 0 or age > float(self.config.opposite_confirmation_max_age_seconds):
                    self._opposite_confirmation_counts[symbol] = 0
            count = self._opposite_confirmation_counts.get(symbol, 0) + 1 if confirmed else 0
            self._opposite_confirmation_counts[symbol] = count
            self._opposite_confirms[symbol] = count >= self.config.confirm_ticks
            if confirmed:
                self._opposite_confirmation_at[symbol] = now
            else:
                self._opposite_confirmation_at.pop(symbol, None)
            self._armed[symbol] = True
            self._status[symbol] = (
                f"OPPOSITE CONFIRMING ({count}/{self.config.confirm_ticks})"
                if confirmed and count < self.config.confirm_ticks
                else "OPPOSITE CONFIRMED (NOT TRADED)"
                if confirmed else "OPPOSITE SIDE (NOT TRADED)"
            )
            return None

        if bias == BiasDirection.NEUTRAL:
            self._condition_flags[symbol] = (False, False)
            self._opposite_confirms[symbol] = False
            self._opposite_confirmation_counts[symbol] = 0
            self._opposite_confirmation_at.pop(symbol, None)
        else:
            self._condition_flags[symbol] = (state.cond1_passed, state.cond2_passed)

        qualified_now = state.cond1_passed and state.cond2_passed
        if not qualified_now:
            self._armed[symbol] = True            # setup dropped -> allowed to fire again later

        if bias == BiasDirection.NEUTRAL:
            self._status[symbol] = "NO DIRECTION"
            return None
        if not state.is_triggered:
            self._status[symbol] = (f"CONFIRMING ({state.consecutive_confirmations}/{self.config.confirm_ticks})"
                                    if qualified_now else "TRACKING")
            return None

        # ---- qualified: apply no-consecutive-entry rules, then race for the token ----
        if not self._armed.get(symbol, True):
            self._status[symbol] = "WAITING RE-ARM"      # still the SAME signal that was just traded
            return None
        if self.config.dual_confirmation:
            max_age = float(self.config.opposite_confirmation_max_age_seconds)
            opp = [sym for sym, sl in self._by_symbol.items() if sl.side != slot.side]
            fresh_confirmation = False
            confirmation_progress = 0
            for opp_symbol in opp:
                confirmed_at = self._opposite_confirmation_at.get(opp_symbol)
                if confirmed_at is None:
                    continue
                age = (now - confirmed_at).total_seconds()
                if age < 0 or age > max_age:
                    self._opposite_confirms[opp_symbol] = False
                    self._opposite_confirmation_counts[opp_symbol] = 0
                    self._opposite_confirmation_at.pop(opp_symbol, None)
                    continue
                confirmation_progress = max(
                    confirmation_progress,
                    self._opposite_confirmation_counts.get(opp_symbol, 0),
                )
                if (self._opposite_confirms.get(opp_symbol, False)
                        and self._opposite_confirmation_counts.get(opp_symbol, 0) >= self.config.confirm_ticks):
                    fresh_confirmation = True
                    break
            if not fresh_confirmation:
                self._status[symbol] = (
                    f"WAITING DUAL CONFIRMATION ({confirmation_progress}/{self.config.confirm_ticks})"
                )
                return None
        decision = self.guard.can_enter(now)
        if not decision.allowed:
            if symbol != self.winner_symbol:
                self._status[symbol] = f"BLOCKED: {decision.reason}"
            return None

        signal = ExecutionSignal(
            instrument_side=state.instrument_side,
            symbol=symbol,
            trigger_price=Decimal(ltp),
            timestamp=now.isoformat(),
            reason=f"{state.reason} | spot {self.spot_ltp} vs window reference {self.window_reference} -> {bias.value}",
        )
        if not self.arbiter.claim_sync(signal):
            self._status[symbol] = "LOST RACE"
            return None

        self.guard.on_entry_submitted()
        self.winner_symbol = symbol
        self._status[symbol] = "QUALIFIED (TRIGGER WINNER)"
        for other, st in self._status.items():
            if other != symbol:
                self._status[other] = "LOCKED OUT"
        return signal

    def on_entry_rejected(self, symbol: str) -> None:
        """Entry order was refused by the broker: free the token so a fresh signal can retry."""
        self.guard.on_entry_rejected()
        self.winner_symbol = None
        self.arbiter.reopen()
        self._armed[symbol] = False          # must show a non-qualifying tick first (no hammering)
        for sym in self._status:
            self._status[sym] = "WAITING RE-ARM"

    # ---- after the trade ---------------------------------------------------
    def on_trade_closed(self, now: datetime) -> None:
        """Call when the position is fully exited (target / SL / square-off). Current window stays sealed."""
        self.guard.on_position_closed(now)
        for sym in self._armed:
            self._armed[sym] = False
        self.winner_symbol = None
        self.arbiter.seal_window()
        for sym in self._status:
            self._status[sym] = "LOCKED OUT"

    def on_window_replaced(self) -> None:
        """Reset signal/confirmation streaks cleanly when a new trigger window replaces the prior one."""
        self.winner_symbol = None
        self.aborted_sides.clear()
        self._opposite_confirms.clear()
        self._opposite_confirmation_counts.clear()
        self._opposite_confirmation_at.clear()
        for sym, eng in self._engines.items():
            eng.reset_confirmations()
            self._armed[sym] = True
            if sym in self._status and self._status[sym] not in ("DISABLED", "UNAVAILABLE"):
                self._status[sym] = "TRACKING"
        self.arbiter.reopen()

    def restore_after_restart(self, trades_today: int, position_open: bool, entry_pending: bool = False,
                              last_exit_at: Optional[datetime] = None, now: Optional[datetime] = None,
                              window_traded: Optional[bool] = None) -> None:
        """Re-seed from DB + broker so a restart can never create a second entry in the same window."""
        self.guard.seed(trades_today, position_open, entry_pending, last_exit_at, window_traded=window_traded)
        if not self.guard.can_enter(now or datetime.now()).allowed:  # engine always passes an IST 'now'
            self.arbiter.seal_window()

    # ---- UI snapshot ---------------------------------------------------------
    def snapshot(self) -> dict:
        def row(s: StrikeSlot) -> dict:
            st = self._states.get(s.symbol) if s.symbol else None
            return {
                "side": s.side.value, "offset_points": s.offset_points, "enabled": s.enabled,
                "strike": s.strike, "symbol": s.symbol, "resolved": s.resolved,
                "trigger_level": float(self.trigger_level(s)) if self.window_reference is not None else None,
                "level_eligible": bool(s.enabled and s.resolved and self.spot_ltp is not None
                                       and self._status.get(s.symbol) != "WAITING FOR FRESH QUOTE"
                                       and s.side not in self.aborted_sides and self.level_reached(s)
                                       and self.direction() == (BiasDirection.BULLISH if s.side == InstrumentSide.CE else BiasDirection.BEARISH)),
                "average": float(
                    s.average if s.average is not None else
                    self.config.ce_default_average if s.side == InstrumentSide.CE
                    else self.config.pe_default_average
                ),
                "open": float(st.open_price) if st else None,
                "ltp": float(st.current_ltp) if st else None,
                "cond1_open_vs_avg": self._condition_flags.get(s.symbol, (False, False))[0] if s.symbol else False,
                "cond2_ltp_vs_avg": self._condition_flags.get(s.symbol, (False, False))[1] if s.symbol else False,
                "confirmations": st.consecutive_confirmations if st else 0,
                "required_confirmations": self.config.confirm_ticks,
                "dual_confirmations": self._opposite_confirmation_counts.get(s.symbol, 0) if s.symbol else 0,
                "dual_confirmed": self._opposite_confirms.get(s.symbol, False) if s.symbol else False,
                "status": self._status.get(s.symbol, "DISABLED" if not s.enabled else ("UNAVAILABLE" if not s.resolved else "IDLE")) if s.symbol or not s.enabled else "UNAVAILABLE",
                "is_winner": s.symbol is not None and s.symbol == self.winner_symbol,
            }
        return {
            "spot_open": float(self.window_reference) if self.window_reference is not None else None,
            "window_reference": float(self.window_reference) if self.window_reference is not None else None,
            "aborted_sides": sorted(side.value for side in self.aborted_sides),
            "spot_ltp": float(self.spot_ltp) if self.spot_ltp is not None else None,
            "direction": self.direction().value,
            "trades_today": self.guard.trades_today,
            "window_start": self.arbiter.window_start,
            "window_end": self.arbiter.window_end,
            "window_traded": self.guard.window_traded,
            "guard_state": self.guard.state.value,
            "ce": [row(s) for s in self.config.ce_slots],
            "pe": [row(s) for s in self.config.pe_slots],
        }
