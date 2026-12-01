"""
src/core/charges.py
Round-trip transaction-cost model for one long option trade (buy then sell).
Rates are config-driven (config/settings.py PaperEngineConfig); verify them against your broker's
contract note - STT for option sales was raised to 0.15% on 1-Apr-2026.
"""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from config.settings import PaperEngineConfig

_TWO = Decimal("0.01")


@dataclass(frozen=True)
class Charges:
    brokerage: Decimal
    stt: Decimal
    exchange_fee: Decimal
    gst: Decimal
    stamp_duty: Decimal
    sebi_fee: Decimal

    @property
    def total(self) -> Decimal:
        return (self.brokerage + self.stt + self.exchange_fee + self.gst + self.stamp_duty + self.sebi_fee).quantize(_TWO, ROUND_HALF_UP)


def round_trip_charges(buy_price: Decimal, sell_price: Decimal, quantity: int, cfg: PaperEngineConfig) -> Charges:
    if quantity <= 0:
        return Charges(brokerage=Decimal("0"), stt=Decimal("0"), exchange_fee=Decimal("0"),
                       gst=Decimal("0"), stamp_duty=Decimal("0"), sebi_fee=Decimal("0"))
    buy_value = Decimal(buy_price) * quantity
    sell_value = Decimal(sell_price) * quantity
    brokerage = cfg.brokerage_per_order * 2                       # one buy order + one sell order
    stt = sell_value * cfg.stt_rate                                # STT applies on the sell side premium
    exchange_fee = (buy_value + sell_value) * cfg.exchange_txn_fee_rate
    sebi = (buy_value + sell_value) * cfg.sebi_fee_rate
    gst = (brokerage + exchange_fee + sebi) * cfg.gst_rate         # GST on brokerage + exchange + SEBI fees (not on STT/stamp)
    stamp = buy_value * cfg.stamp_duty_rate                        # stamp duty on the buy side
    return Charges(*(x.quantize(_TWO, ROUND_HALF_UP) for x in (brokerage, stt, exchange_fee, gst, stamp, sebi)))


def partial_exit_charges(entry_price: Decimal, exit_price: Decimal, quantity: int,
                         initial_quantity: int, cfg: PaperEngineConfig,
                         first_fill_for_exit_order: bool) -> Charges:
    """Allocate entry-side costs pro-rata and exit-side costs to each partial exit.

    Brokerage for the entry order is allocated across the original position quantity.
    Brokerage for each distinct exit order is charged once, on its first observed fill.
    Turnover-based levies are calculated on the incremental fill quantity only.
    """
    if quantity <= 0 or initial_quantity <= 0 or quantity > initial_quantity:
        raise ValueError("Invalid partial-exit quantity")
    buy_value = Decimal(entry_price) * quantity
    sell_value = Decimal(exit_price) * quantity
    entry_brokerage_share = cfg.brokerage_per_order * Decimal(quantity) / Decimal(initial_quantity)
    exit_brokerage = cfg.brokerage_per_order if first_fill_for_exit_order else Decimal("0")
    brokerage = entry_brokerage_share + exit_brokerage
    stt = sell_value * cfg.stt_rate
    exchange_fee = (buy_value + sell_value) * cfg.exchange_txn_fee_rate
    sebi = (buy_value + sell_value) * cfg.sebi_fee_rate
    gst = (brokerage + exchange_fee + sebi) * cfg.gst_rate
    stamp = buy_value * cfg.stamp_duty_rate
    return Charges(*(x.quantize(_TWO, ROUND_HALF_UP)
                     for x in (brokerage, stt, exchange_fee, gst, stamp, sebi)))


def round_to_tick(price: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    """Exchanges reject prices that are not a multiple of the tick size."""
    tick_dec = tick if isinstance(tick, Decimal) else Decimal(str(tick))
    if tick_dec <= 0:
        raise ValueError("tick must be > 0")
    price_dec = price if isinstance(price, Decimal) else Decimal(str(price))
    return (price_dec / tick_dec).quantize(Decimal("1"), ROUND_HALF_UP) * tick_dec
