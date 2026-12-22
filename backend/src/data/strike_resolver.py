"""
src/data/strike_resolver.py
Resolves ATM / ATM±N strikes from pre-open indicative price and finds nearest weekly expiry.
"""
from typing import List, Tuple, Optional
from decimal import Decimal
from datetime import datetime, date
from zoneinfo import ZoneInfo
import logging
from src.brokers.models import InstrumentInfo

logger = logging.getLogger("TradeBot.StrikeResolver")

class StrikeResolver:
    DEFAULT_STEP_MAP = {
        "NIFTY": 50,
        "BANKNIFTY": 100,
        "FINNIFTY": 50,
        "MIDCPNIFTY": 25,
        "SENSEX": 100,
        "BANKEX": 100,
    }

    @staticmethod
    def get_default_step(underlying: str) -> int:
        """Returns the default strike interval step for known indices, or 50 as fallback."""
        return StrikeResolver.DEFAULT_STEP_MAP.get(underlying.upper(), 50)

    @staticmethod
    def calculate_atm_strike(index_level: Decimal, step: int = 50) -> int:
        """
        Rounds index/stock level to nearest strike step (default 50 for Nifty, 100 for BankNifty, etc.).
        e.g., 25424 -> 25400 with step=50, 52380 -> 52400 with step=100.
        """
        if step <= 0:
            step = 50
        # Half-up on Decimal. Python's round() is half-to-even, which made
        # 25025->25000 but 25075->25100 (inconsistent at exact midpoints).
        from decimal import ROUND_HALF_UP
        steps = (Decimal(str(index_level)) / Decimal(step)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return int(steps * step)

    @staticmethod
    def select_strike_rule(market_open: Decimal, current_price: Decimal, average_price: Decimal) -> str:
        """
        Determines which strike rule to use based on market direction:
        - Upward momentum (price above open and above average) -> "ATM+1"
        - Downward momentum (price below open and below average) -> "ATM-1"
        - Otherwise -> "ATM"
        """
        if current_price > market_open and current_price > average_price:
            return "ATM+1"
        if current_price < market_open and current_price < average_price:
            return "ATM-1"
        return "ATM"

    @staticmethod
    def resolve_contracts(
        instruments: List[InstrumentInfo],
        underlying: str,
        spot_price: Decimal,
        strike_rule: str = "ATM",
        today_date: Optional[date] = None,
        step: Optional[int] = None
    ) -> Tuple[Optional[InstrumentInfo], Optional[InstrumentInfo]]:
        """
        Filters option instruments for the nearest weekly/monthly expiry and selects CE & PE.
        Supports dynamic underlying assets (NIFTY, BANKNIFTY, FINNIFTY, STOCKS) and configurable strike steps.
        """
        if today_date is None:
            today_date = datetime.now(ZoneInfo("Asia/Kolkata")).date()

        if step is None or step <= 0:
            step = StrikeResolver.get_default_step(underlying)

        atm_strike = StrikeResolver.calculate_atm_strike(spot_price, step=step)
        
        # Determine target strike based on rule (ATM, ATM+1, ATM-1)
        target_strike = atm_strike
        if strike_rule == "ATM+1":
            target_strike = atm_strike + step
        elif strike_rule == "ATM-1":
            target_strike = atm_strike - step

        # Filter option contracts for the given underlying with expiry >= today (case-insensitive)
        def _exp_date(exp) -> date:
            return exp.date() if isinstance(exp, datetime) else exp

        candidates = [
            inst for inst in instruments
            if inst.name and inst.name.upper() == underlying.upper()
            and inst.instrument_type in ("CE", "PE")
            and inst.expiry is not None and _exp_date(inst.expiry) >= today_date
        ]

        if not candidates:
            logger.warning(f"No candidate option contracts found for {underlying}")
            return None, None

        # Find nearest expiry date
        nearest_expiry = min(_exp_date(inst.expiry) for inst in candidates)

        ce_contract = None
        pe_contract = None

        for inst in candidates:
            if _exp_date(inst.expiry) == nearest_expiry and inst.strike == Decimal(str(target_strike)):
                if inst.instrument_type == "CE":
                    ce_contract = inst
                elif inst.instrument_type == "PE":
                    pe_contract = inst

        logger.info(
            f"Resolved {underlying} Strike {target_strike} (Rule: {strike_rule}) | "
            f"Expiry: {nearest_expiry.strftime('%Y-%m-%d')} | "
            f"CE: {ce_contract.tradingsymbol if ce_contract else 'None'}, "
            f"PE: {pe_contract.tradingsymbol if pe_contract else 'None'}"
        )
        return ce_contract, pe_contract

