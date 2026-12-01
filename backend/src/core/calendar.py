"""
src/core/calendar.py
NSE trading-day check (weekends + config/holidays_nse_<year>.json). The holiday file used to be
loaded by nothing, so the bot would try to trade on exchange holidays.
"""
import json
import logging
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Set

logger = logging.getLogger("TradeBot.Calendar")
CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"


@lru_cache(maxsize=8)
def _holidays(year: int) -> Set[str]:
    path = CONFIG_DIR / f"holidays_nse_{year}.json"
    if not path.exists():
        logger.warning("No holiday calendar for %s (%s): only weekends are treated as closed.", year, path.name)
        return set()
    return {h["date"] for h in json.loads(path.read_text(encoding="utf-8")).get("holidays", [])}


def is_trading_day(d: date) -> bool:
    if isinstance(d, datetime):
        d = d.date()
    return d.weekday() < 5 and d.isoformat() not in _holidays(d.year)
