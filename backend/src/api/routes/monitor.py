"""
src/api/routes/monitor.py
Live state served to the dashboard (REST + WebSocket). Everything here is written by the
TradingEngine; there is no seeded/demo data - an idle bot shows an idle dashboard.
"""
import asyncio
import logging
from datetime import datetime
from typing import Any, Dict

import zoneinfo
from fastapi import APIRouter, Depends

from config.settings import global_settings
from src.api.auth import verify_token_durable as verify_token

router = APIRouter(prefix="/api/monitor", tags=["Monitor"], dependencies=[Depends(verify_token)])
IST = zoneinfo.ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("TradeBot.Monitor")

state_cache: Dict[str, Any] = {
    "fsm_state": "SYSTEM_INIT",
    "broker_name": global_settings.BROKER_TYPE,
    "trade_mode": global_settings.TRADE_MODE,
    "is_paused": False,
    "kill_switch_active": False,
    "stale_feed": False,
    "trading_day": True,
    "message": "Starting",
    "spot_price": None,
    "spot_open": None,
    "bias": "NEUTRAL",
    "bias_rationale": "Waiting for the market open",
    "trades_today": 0,
    "pool": None,
    "position": None,
    "event_journal": [],
}


_pending_persist_tasks: set[asyncio.Task] = set()


def append_event_log(level: str, category: str, event_name: str, message: str) -> None:
    """Adds to the in-memory journal (newest first) and persists to the DB when a loop is running."""
    entry = {
        "timestamp": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
        "level": level, "category": category, "event_name": event_name, "message": message,
    }
    state_cache["event_journal"].insert(0, entry)
    del state_cache["event_journal"][200:]
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_persist(level, category, event_name, message))
    _pending_persist_tasks.add(task)
    task.add_done_callback(_pending_persist_tasks.discard)


async def _persist(level: str, category: str, event_name: str, message: str) -> None:
    try:
        from src.storage.session import AsyncSessionLocal
        from src.storage.repository import EventLogger
        async with AsyncSessionLocal() as s:
            await EventLogger.log_event(s, level, category, event_name, message)
    except Exception as exc:  # journaling must never break trading
        logger.debug("Event persistence failed: %s", exc)


@router.get("/status")
async def get_live_status():
    return state_cache


@router.get("/events")
async def get_events():
    return state_cache["event_journal"]


@router.post("/events/clear")
async def clear_events():
    from sqlalchemy import delete
    from src.storage.models import EventLog
    from src.storage.session import AsyncSessionLocal

    async with AsyncSessionLocal() as s:
        res = await s.execute(delete(EventLog))
        await s.commit()
        deleted = res.rowcount or 0
    state_cache["event_journal"] = []
    return {"status": "SUCCESS", "deleted": deleted}
