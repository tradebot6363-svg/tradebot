"""
src/brokers/models.py
Canonical domain models for broker interactions, independent of specific broker APIs.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from enum import Enum

class BrokerOrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL_LIMIT = "SL"
    SL_MARKET = "SL-M"

class BrokerOrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

class BrokerOrderStatus(str, Enum):
    OPEN = "OPEN"
    COMPLETE = "COMPLETE"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    TRIGGER_PENDING = "TRIGGER_PENDING"   # resting SL order, trigger not yet hit
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    UNKNOWN = "UNKNOWN"  # broker state cannot be confirmed; never retry blindly

@dataclass
class InstrumentInfo:
    instrument_token: int
    exchange_token: int
    tradingsymbol: str
    name: str
    last_price: Decimal
    expiry: Optional[datetime]
    strike: Optional[Decimal]
    tick_size: Decimal
    lot_size: int
    instrument_type: str  # CE, PE, EQ, FUT
    segment: str
    exchange: str

@dataclass
class BrokerOrderRequest:
    tradingsymbol: str
    exchange: str
    transaction_type: BrokerOrderSide
    quantity: int
    order_type: BrokerOrderType
    price: Optional[Decimal] = None
    trigger_price: Optional[Decimal] = None
    tag: Optional[str] = None

@dataclass
class BrokerOrderResponse:
    order_id: str
    status: BrokerOrderStatus
    message: Optional[str] = None

@dataclass
class Quote:
    """Market-data snapshot for one instrument."""
    symbol: str
    ltp: Decimal
    open: Optional[Decimal] = None      # session open (None / 0 until the first trade)
    bid: Optional[Decimal] = None
    ask: Optional[Decimal] = None
    depth_qty: Optional[int] = None     # best-bid/ask quantity if available
    observed_at: Optional[datetime] = None


def quote_timestamp(value) -> Optional[datetime]:
    """Convert exchange timestamps to aware datetimes. Missing timestamps stay unknown."""
    if value is None:
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        elif str(value).isdigit():
            stamp = int(value)
            if stamp <= 0:
                return None
            return datetime.fromtimestamp(stamp / 1000 if stamp > 10**12 else stamp, timezone.utc)
        else:
            dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    except (ValueError, OverflowError, OSError):
        return None


@dataclass
class OrderStatusInfo:
    order_id: str
    status: BrokerOrderStatus
    filled_qty: int = 0
    average_price: Optional[Decimal] = None
    message: Optional[str] = None


@dataclass
class BrokerPosition:
    tradingsymbol: str
    exchange: str
    instrument_token: int
    quantity: int
    average_price: Decimal
    last_price: Decimal
    pnl: Decimal



@dataclass
class BrokerOrderSnapshot:
    """Normalized broker order-book row used for restart reconciliation."""
    order_id: str
    tradingsymbol: str
    exchange: str
    transaction_type: BrokerOrderSide
    quantity: int
    status: BrokerOrderStatus
    filled_qty: int = 0
    average_price: Optional[Decimal] = None
    trigger_price: Optional[Decimal] = None
    tag: Optional[str] = None
    instrument_token: Optional[int] = None


@dataclass
class BrokerTradeRecord:
    """Normalized individual broker fill/trade record."""
    broker_name: str
    account_key: str
    broker_trade_id: str
    broker_order_id: str
    exchange: str
    trading_symbol: str
    transaction_side: BrokerOrderSide
    filled_quantity: int
    fill_price: Decimal
    fill_timestamp: datetime
    product_type: str
    raw_response: dict
    identity_is_fallback: bool = False
