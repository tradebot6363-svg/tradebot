"""
src/core/race_arbiter.py
Thread-safe mutex preventing duplicate or competing entries.
Only the first valid qualified signal executes; the other side is immediately locked out.
Uses threading.Lock for sub-microsecond atomic serialization without socket dependencies.
"""
import threading
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
from src.core.conditions import InstrumentSide

@dataclass(frozen=True)
class ExecutionSignal:
    instrument_side: InstrumentSide
    symbol: str
    trigger_price: Decimal
    timestamp: str
    reason: str

class RaceArbiter:
    def __init__(self, window_start: str = "09:15", window_end: str = "09:20"):
        self._lock = threading.Lock()
        self._winner: Optional[ExecutionSignal] = None
        self._is_sealed = False
        self._window_start = window_start
        self._window_end = window_end

    @property
    def window_start(self) -> str:
        return self._window_start

    @property
    def window_end(self) -> str:
        return self._window_end

    def set_window(self, start_time: str, end_time: str) -> None:
        """Dynamically configure the active trading trigger window."""
        self.validate_window(start_time, end_time)
        with self._lock:
            self._window_start = start_time
            self._window_end = end_time

    @staticmethod
    def _to_seconds(time_str: str) -> int:
        """'HH:MM' or 'HH:MM:SS' -> seconds since midnight."""
        parts = [int(x) for x in time_str.split(":")]
        if len(parts) not in (2, 3):
            raise ValueError(f"Invalid time: {time_str!r}")
        while len(parts) < 3:
            parts.append(0)
        h, m, s = parts[:3]
        if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59):
            raise ValueError(f"Invalid time: {time_str!r}")
        return h * 3600 + m * 60 + s

    @classmethod
    def validate_window(
        cls,
        start_time: str,
        end_time: str,
        min_start: Optional[str] = None,
        max_end: Optional[str] = None,
    ) -> None:
        start_sec = cls._to_seconds(start_time)
        end_sec = cls._to_seconds(end_time)
        if start_sec >= end_sec:
            raise ValueError("Trigger window start must be before its end")
        if min_start is not None and start_sec < cls._to_seconds(min_start):
            raise ValueError(f"Trigger window start must be at or after {min_start}")
        if max_end is not None and end_sec > cls._to_seconds(max_end):
            raise ValueError(f"Trigger window end must be at or before {max_end}")

    def is_within_window(self, time_str: str) -> bool:
        """
        True if 'HH:MM' / 'HH:MM:SS' lies in [window_start, window_end].
        Seconds are honoured: with a 09:15-09:20 window, 09:20:00 is the last
        accepted instant and 09:20:01..09:20:59 are rejected
        (the old HH:MM-only compare accepted the whole 09:20 minute).
        """
        t = self._to_seconds(time_str)
        return self._to_seconds(self._window_start) <= t <= self._to_seconds(self._window_end)

    @property
    def has_winner(self) -> bool:
        return self._winner is not None

    @property
    def is_sealed(self) -> bool:
        return self._is_sealed

    @property
    def winner(self) -> Optional[ExecutionSignal]:
        return self._winner

    async def claim_execution(self, signal: ExecutionSignal) -> bool:
        """
        Attempts to claim the single daily execution token.
        Returns True if this signal acquired the token first; False otherwise.
        """
        return self.claim_sync(signal)

    def claim_sync(self, signal: ExecutionSignal) -> bool:
        """Synchronous atomic claim method."""
        if self._is_sealed:
            return False

        with self._lock:
            if self._winner is not None or self._is_sealed:
                return False
            
            self._winner = signal
            self._is_sealed = True
            return True

    def seal_window(self) -> None:
        """Explicitly seals the window (e.g. at 09:20:00 IST), forbidding further claims."""
        with self._lock:
            self._is_sealed = True

    def reopen(self) -> None:
        """
        Re-arm the single execution token when a trigger window is replaced or an entry
        is rejected by the broker. Active callers never reopen an already-traded window.
        """
        with self._lock:
            self._winner = None
            self._is_sealed = False

    def reset_for_new_day(self) -> None:
        """Resets the arbiter state for a fresh trading day."""
        with self._lock:
            self._winner = None
            self._is_sealed = False
