"""
src/brokers/base.py
Abstract base class definition for broker adapters.
"""
from abc import ABC, abstractmethod
from typing import List, Dict, Optional, Iterable
from decimal import Decimal
from src.brokers.models import (
    BrokerOrderRequest, BrokerOrderResponse,
    BrokerPosition, InstrumentInfo, Quote, OrderStatusInfo, BrokerOrderSnapshot,
    BrokerTradeRecord,
)

class IBrokerAdapter(ABC):
    @abstractmethod
    async def authenticate(self) -> bool:
        """Authenticates session with broker via API keys or automated TOTP."""
        pass

    @abstractmethod
    async def get_instruments(self, exchange: str = "NFO") -> List[InstrumentInfo]:
        """Fetches and caches daily master instrument dump from broker."""
        pass

    @abstractmethod
    async def get_available_margin(self) -> Decimal:
        """Retrieves free cash / available trading margin in INR."""
        pass

    @abstractmethod
    async def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
        """Submits an order to the broker with validation and error handling."""
        pass

    @abstractmethod
    async def modify_order(
        self,
        order_id: str,
        price: Optional[Decimal] = None,
        trigger_price: Optional[Decimal] = None,
        quantity: Optional[int] = None
    ) -> bool:
        """Modifies an existing open order (e.g. dynamic trailing SL)."""
        pass

    @abstractmethod
    async def cancel_order(self, order_id: str) -> bool:
        """Cancels an open pending or trigger order."""
        pass

    async def get_order_book(self) -> List[BrokerOrderSnapshot]:
        """Fetch the complete broker order book. Raises on unavailable/ambiguous data."""
        raise NotImplementedError("Broker adapter does not implement order book")

    async def get_order_history(self) -> List[BrokerOrderSnapshot]:
        """Fetch broker order history for replay/reconciliation."""
        raise NotImplementedError("Broker adapter does not implement order history")

    async def get_trade_history(self) -> List[BrokerTradeRecord]:
        """Fetch individual trade/fill history. Raises on unavailable broker data."""
        raise NotImplementedError("Broker adapter does not implement trade history")

    @abstractmethod
    async def get_positions(self) -> List[BrokerPosition]:
        """Fetches active day positions from the broker."""
        pass


    @abstractmethod
    async def get_quotes(self, instruments: Iterable[InstrumentInfo]) -> Dict[str, Quote]:
        """Live quotes (LTP + session open) keyed by tradingsymbol."""
        pass

    @abstractmethod
    async def get_order_status(self, order_id: str) -> OrderStatusInfo:
        """Current status / fill of one order (needed because place_order only acks submission)."""
        pass

    async def on_market_data(self, quotes: Dict[str, Quote]) -> None:
        """Hook the engine calls after every poll. Real brokers ignore it; the paper broker uses it to match resting orders."""
        return None

    def get_spot_instrument(self, underlying: str) -> Optional[InstrumentInfo]:
        """Spot-index instrument used to capture the market-open price."""
        return None
