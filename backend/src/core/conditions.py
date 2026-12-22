"""
src/core/conditions.py
High-frequency dynamic condition evaluation running on incoming ticks.
"""
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Optional
from src.core.bias import BiasDirection

class InstrumentSide(str, Enum):
    CE = "CE"
    PE = "PE"

class OppositeAction(str, Enum):
    SKIP = "SKIP"
    BUY_OPPOSITE = "BUY_OPPOSITE"
    SELL = "SELL"

@dataclass
class ConditionState:
    instrument_side: InstrumentSide
    open_price: Decimal
    current_ltp: Decimal
    user_average: Decimal
    reference_price: Decimal
    
    cond1_passed: bool = False
    cond2_passed: bool = False
    consecutive_confirmations: int = 0
    is_triggered: bool = False
    reason: str = ""

class ConditionEngine:
    def __init__(
        self,
        instrument_side: InstrumentSide,
        user_average: Decimal,
        opposite_action: OppositeAction = OppositeAction.SKIP,
        required_confirmations: int = 2
    ):
        if opposite_action == OppositeAction.SELL:
            # The bot is BUY_ONLY. SELL used to fall into the BUY_OPPOSITE branch and silently BUY.
            raise ValueError("OppositeAction.SELL is not supported (strategy is BUY_ONLY)")
        if required_confirmations < 1:
            raise ValueError("required_confirmations must be >= 1")
        self.instrument_side = instrument_side
        self.user_average = user_average
        self.reference_price = user_average  # Configurable: user_average as decided in Sec 11
        self.opposite_action = opposite_action
        self.required_confirmations = required_confirmations
        
        self.open_price: Optional[Decimal] = None
        self._consecutive_count = 0
        self._last_tick_ltp: Optional[Decimal] = None  # tick deduplication

    def set_open_price(self, open_price: Decimal) -> None:
        self.open_price = open_price

    def reset_confirmations(self) -> None:
        self._consecutive_count = 0
        self._last_tick_ltp = None

    def reversed_conditions_met(self, ltp: Decimal) -> bool:
        """
        'Open Below & Average Below' leg of the spec's decision matrix: the option opened below
        its average and is currently trading below it. Used ONLY as confirmation of direction
        from the opposite side - an opposite-side option is never bought.
        """
        if self.open_price is None:
            return False
        return self.open_price < self.reference_price and ltp < self.user_average

    def evaluate_tick(self, ltp: Decimal, bias: BiasDirection) -> ConditionState:
        """
        Dynamically evaluated on every market tick.
        Deduplicates identical LTP values from cached WebSocket ticks to prevent
        a single real tick polled multiple times from counting as multiple confirmations.
        """
        if self.open_price is None:
            return ConditionState(
                instrument_side=self.instrument_side,
                open_price=Decimal("0.0"),
                current_ltp=ltp,
                user_average=self.user_average,
                reference_price=self.reference_price,
                reason="Waiting for instrument 09:15 open price"
            )

        # NEUTRAL (or no direction) = no-trade. Previously NEUTRAL fell into the
        # "opposite setup" branch, so BUY_OPPOSITE/SELL traded BOTH sides on a neutral day.
        if bias == BiasDirection.NEUTRAL:
            self._consecutive_count = 0
            return ConditionState(
                instrument_side=self.instrument_side,
                open_price=self.open_price,
                current_ltp=ltp,
                user_average=self.user_average,
                reference_price=self.reference_price,
                reason="NEUTRAL bias: no-trade"
            )

        # --- Tick deduplication: skip if LTP hasn't changed since last eval ---
        if self._last_tick_ltp is not None and ltp == self._last_tick_ltp:
            # Return current state without incrementing confirmation counter
            return ConditionState(
                instrument_side=self.instrument_side,
                open_price=self.open_price,
                current_ltp=ltp,
                user_average=self.user_average,
                reference_price=self.reference_price,
                cond1_passed=getattr(self, "_last_cond1", False),
                cond2_passed=getattr(self, "_last_cond2", False),
                consecutive_confirmations=self._consecutive_count,
                is_triggered=self._consecutive_count >= self.required_confirmations,
                reason=f"Duplicate tick {ltp} skipped ({self._consecutive_count}/{self.required_confirmations})"
            )
        self._last_tick_ltp = ltp

        # Check alignment with Market Bias
        is_aligned = (
            (bias == BiasDirection.BULLISH and self.instrument_side == InstrumentSide.CE) or
            (bias == BiasDirection.BEARISH and self.instrument_side == InstrumentSide.PE)
        )

        cond1_passed = False
        cond2_passed = False

        if is_aligned:
            # Primary Setup:
            # Condition 1: Option Open > Reference (User Average)
            # Condition 2: Option LTP > User Average
            cond1_passed = self.open_price > self.reference_price
            cond2_passed = ltp > self.user_average
        else:
            # Opposite Setup (PE in Bullish / CE in Bearish)
            if self.opposite_action == OppositeAction.SKIP:
                self._consecutive_count = 0
                return ConditionState(
                    instrument_side=self.instrument_side,
                    open_price=self.open_price,
                    current_ltp=ltp,
                    user_average=self.user_average,
                    reference_price=self.reference_price,
                    cond1_passed=False,
                    cond2_passed=False,
                    consecutive_confirmations=0,
                    is_triggered=False,
                    reason=f"Opposite setup detected ({self.instrument_side.value} during {bias.value}); configured to SKIP"
                )
            else:
                cond1_passed = self.open_price < self.reference_price
                cond2_passed = ltp < self.user_average

        # Check if both conditions hold simultaneously
        if cond1_passed and cond2_passed:
            self._consecutive_count += 1
        else:
            self._consecutive_count = 0

        self._last_cond1 = cond1_passed
        self._last_cond2 = cond2_passed
        is_triggered = self._consecutive_count >= self.required_confirmations

        op_sym = ">" if is_aligned else "<"
        reason = (
            f"Qualified ({self._consecutive_count}/{self.required_confirmations} ticks)"
            if is_triggered
            else f"C1(Open{op_sym}{self.reference_price})={cond1_passed}, C2(LTP{op_sym}{self.user_average})={cond2_passed}"
        )

        return ConditionState(
            instrument_side=self.instrument_side,
            open_price=self.open_price,
            current_ltp=ltp,
            user_average=self.user_average,
            reference_price=self.reference_price,
            cond1_passed=cond1_passed,
            cond2_passed=cond2_passed,
            consecutive_confirmations=self._consecutive_count,
            is_triggered=is_triggered,
            reason=reason
        )

