"""
src/core/risk.py
Pre-trade safeguards and dynamic real-time exchange trailing SL manager.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple
from enum import Enum

class RiskRejectReason(str, Enum):
    SPREAD_TOO_WIDE = "SPREAD_TOO_WIDE"
    DEPTH_TOO_THIN = "DEPTH_TOO_THIN"
    EXCEEDS_MAX_ORDER_VALUE = "EXCEEDS_MAX_ORDER_VALUE"
    EXCEEDS_MAX_LOTS = "EXCEEDS_MAX_LOTS"
    MAX_DAILY_LOSS_EXCEEDED = "MAX_DAILY_LOSS_EXCEEDED"
    KILL_SWITCH_ACTIVE = "KILL_SWITCH_ACTIVE"
    OUTSIDE_TRIGGER_WINDOW = "OUTSIDE_TRIGGER_WINDOW"

@dataclass
class PreTradeRiskConfig:
    max_bid_ask_spread: Decimal = Decimal("2.0")
    min_market_depth: int = 100
    max_order_value: Decimal = Decimal("200000.0")
    max_lots: int = 10
    max_daily_loss: Decimal = Decimal("5000.0")

class DynamicPositionRiskManager:
    def __init__(
        self,
        entry_price: Decimal,
        quantity: int,
        stop_loss_points: Decimal,
        target_points: Decimal,
        trailing_enabled: bool = True,
        trailing_activation_points: Decimal = Decimal("15.0"),
        trailing_step_points: Decimal = Decimal("5.0")
    ):
        if stop_loss_points <= 0 or target_points <= 0:
            raise ValueError("stop_loss_points and target_points must be > 0")
        if trailing_enabled and (trailing_step_points <= 0 or trailing_activation_points <= 0):
            raise ValueError("trailing activation/step points must be > 0 when trailing is enabled")
        self.entry_price = entry_price
        self.quantity = quantity
        self.stop_loss_points = stop_loss_points
        self.target_points = target_points
        
        self.current_stop_loss = max(Decimal("0"), entry_price - stop_loss_points)
        self.exchange_stop_loss = self.current_stop_loss
        self.target_price = entry_price + target_points
        
        self.trailing_enabled = trailing_enabled
        self.trailing_activation_points = trailing_activation_points
        self.trailing_step_points = trailing_step_points
        
        self.highest_ltp_seen = entry_price
        self.is_trailing_active = False

    def on_tick(self, current_ltp: Decimal) -> Tuple[bool, Optional[str], Optional[Decimal]]:
        """
        Dynamically handles price changes.
        Returns:
            (should_exit: bool, exit_reason: Optional[str], new_sl_to_modify: Optional[Decimal])

        IMPORTANT: new_sl_to_modify is the PROPOSED new SL. The caller MUST persist it
        to the exchange/DB FIRST and then call confirm_sl_ratchet() to update in-memory
        state. This prevents in-memory SL from diverging from the exchange SL on failures.
        """
        # 1. Target check
        if current_ltp >= self.target_price:
            return True, "TARGET_HIT", None

        # 2. Hard Stop Loss breach
        if current_ltp <= self.current_stop_loss:
            return True, "STOP_LOSS_HIT", None

        # 3. Dynamic Trailing SL Calculation
        new_sl_modification: Optional[Decimal] = None
        if self.trailing_enabled and current_ltp > self.highest_ltp_seen:
            self.highest_ltp_seen = current_ltp
            profit_points = self.highest_ltp_seen - self.entry_price
            
            if profit_points >= self.trailing_activation_points:
                self.is_trailing_active = True
                
                # Calculate new stepped trailing stop
                excess = profit_points - self.trailing_activation_points
                steps = int(excess // self.trailing_step_points)
                calculated_sl = (self.entry_price - self.stop_loss_points) + (self.trailing_activation_points + (steps * self.trailing_step_points))
                
                # SL must only ratchet upwards, never downwards
                if calculated_sl > self.current_stop_loss:
                    self.current_stop_loss = calculated_sl

        # Emit a ratchet request whenever software SL is ahead of confirmed exchange SL,
        # so failed broker modifications are automatically retried on subsequent ticks.
        if self.current_stop_loss > self.exchange_stop_loss:
            new_sl_modification = self.current_stop_loss

        return False, None, new_sl_modification

    def confirm_sl_ratchet(self, new_sl: Decimal) -> None:
        """Called by the engine AFTER the exchange/DB has been updated successfully."""
        if new_sl > self.current_stop_loss:
            self.current_stop_loss = new_sl
        if new_sl > self.exchange_stop_loss:
            self.exchange_stop_loss = new_sl

    def update_limits(
        self,
        stop_loss_points: Decimal,
        target_points: Decimal,
    ) -> Tuple[bool, Decimal, Decimal]:
        """Dynamically update SL and target distances on an open position."""
        if stop_loss_points <= 0 or target_points <= 0:
            raise ValueError("stop_loss_points and target_points must be > 0")
        old_sl = self.current_stop_loss
        old_target = self.target_price
        self.stop_loss_points = stop_loss_points
        self.target_points = target_points
        self.target_price = self.entry_price + target_points
        base_sl = max(Decimal("0"), self.entry_price - stop_loss_points)
        if self.is_trailing_active:
            if base_sl > self.current_stop_loss:
                self.current_stop_loss = base_sl
        else:
            self.current_stop_loss = base_sl
        changed = (self.current_stop_loss != old_sl) or (self.target_price != old_target)
        return changed, self.current_stop_loss, self.target_price



def check_pre_trade(cfg: PreTradeRiskConfig, *, bid: Optional[Decimal], ask: Optional[Decimal],
                    depth_qty: Optional[int], order_value: Decimal, lots: int,
                    day_pnl: Decimal) -> Optional[RiskRejectReason]:
    """Pre-trade safeguards (config existed but was never enforced). Unknown market-depth data is not a reject."""
    if day_pnl <= -cfg.max_daily_loss:
        return RiskRejectReason.MAX_DAILY_LOSS_EXCEEDED
    if lots > cfg.max_lots:
        return RiskRejectReason.EXCEEDS_MAX_LOTS
    if order_value > cfg.max_order_value:
        return RiskRejectReason.EXCEEDS_MAX_ORDER_VALUE
    if bid is not None and ask is not None and ask > 0 and (ask - bid) > cfg.max_bid_ask_spread:
        return RiskRejectReason.SPREAD_TOO_WIDE
    if depth_qty is not None and depth_qty < cfg.min_market_depth:
        return RiskRejectReason.DEPTH_TOO_THIN
    return None
