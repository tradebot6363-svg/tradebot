"""
src/data/feed_manager.py
Market data subscription manager with 3-second stale-feed watchdog.
"""
from typing import Dict, Callable, Any, Optional
from datetime import datetime
from decimal import Decimal
import asyncio
import logging
from src.core.clock import IClock

logger = logging.getLogger("TradeBot.FeedManager")

class StaleFeedException(Exception):
    pass

class MarketFeedManager:
    def __init__(self, clock: IClock, stale_timeout_seconds: float = 3.0):
        self.clock = clock
        self.stale_timeout = stale_timeout_seconds
        self.last_tick_time: Optional[datetime] = None
        self.last_tick_by_symbol: Dict[str, datetime] = {}
        self.latest_prices: Dict[str, Decimal] = {}
        self.tick_subscribers: Dict[str, list] = {}
        self._is_running = False

    def subscribe(self, symbol: str, callback: Callable[[Decimal], Any]) -> None:
        if symbol not in self.tick_subscribers:
            self.tick_subscribers[symbol] = []
        self.tick_subscribers[symbol].append(callback)

    def on_tick_received(self, symbol: str, price: Decimal) -> None:
        """Called whenever a tick arrives from the broker websocket."""
        tick_time = self.clock.now()
        self.last_tick_time = tick_time
        self.last_tick_by_symbol[symbol] = tick_time
        self.latest_prices[symbol] = price
        
        # Dispatch to registered callbacks
        if symbol in self.tick_subscribers:
            for cb in self.tick_subscribers[symbol]:
                cb(price)

    def check_feed_health(self) -> bool:
        """Returns True if feed is active within stale_timeout; False otherwise."""
        if self.last_tick_time is None:
            return False
        delta = (self.clock.now() - self.last_tick_time).total_seconds()
        is_healthy = delta <= self.stale_timeout
        if not is_healthy:
            logger.warning(f"Feed STALE alert: Last tick was {delta:.2f}s ago (Timeout: {self.stale_timeout}s)")
        return is_healthy


    def is_symbol_healthy(self, symbol: str) -> bool:
        """Return freshness for one instrument; a healthy spot feed cannot mask a stale option."""
        last = self.last_tick_by_symbol.get(symbol)
        if last is None:
            return False
        age = (self.clock.now() - last).total_seconds()
        return 0 <= age <= self.stale_timeout

    def stale_symbols(self, symbols) -> list[str]:
        """List requested instruments that have never ticked or exceeded the stale timeout."""
        return [symbol for symbol in symbols if not self.is_symbol_healthy(symbol)]
