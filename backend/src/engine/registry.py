"""Holds the running TradingEngine so API routes can reach it without circular imports."""
from typing import Optional

engine = None  # type: Optional[object]


def get_engine():
    return engine


def set_engine(e) -> None:
    global engine
    engine = e
