"""
src/api/routes/monitor.py
Live state served to the dashboard (REST + WebSocket). Everything here is written by the
TradingEngine; there is no seeded/demo data - an idle bot shows an idle dashboard.
"""
import asyncio
import json
import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict

import zoneinfo
from fastapi import APIRouter, Depends
from fastapi.responses import Response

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


def format_event_entry(row: Any) -> Dict[str, Any]:
    ts = getattr(row, "timestamp", None)
    if ts is None:
        ts_str = ""
    else:
        aware = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts
        ts_str = aware.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "timestamp": ts_str,
        "level": getattr(row, "level", "INFO"),
        "category": getattr(row, "category", "SYSTEM"),
        "event_name": getattr(row, "event_name", "EVENT"),
        "message": getattr(row, "details", None) or "",
    }


async def load_journal_from_db(session_factory=None, limit: int = 200) -> int:
    """Hydrate in-memory UI journal from recent DB rows on process startup."""
    from src.storage.repository import EventLogger
    if session_factory is None:
        from src.storage.session import AsyncSessionLocal
        session_factory = AsyncSessionLocal
    try:
        async with session_factory() as s:
            rows = await EventLogger.list_recent(s, limit=limit)
    except Exception as exc:
        logger.warning("Failed restoring decision journal from DB: %s", exc)
        return 0
    restored = [format_event_entry(row) for row in rows]
    existing = list(state_cache.get("event_journal") or [])
    if existing:
        seen = {(e.get("timestamp"), e.get("category"), e.get("event_name"), e.get("message")) for e in existing}
        restored = existing + [
            item for item in restored
            if (item.get("timestamp"), item.get("category"), item.get("event_name"), item.get("message")) not in seen
        ]
    state_cache["event_journal"] = restored[:max(1, int(limit))]
    return len(state_cache["event_journal"])


def _sanitize_json(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json(v) for v in value]
    return value


def safe_state_json(payload: Any) -> str:
    return json.dumps(_sanitize_json(payload), default=str, allow_nan=False)


@router.get("/status")
async def get_live_status():
    return Response(content=safe_state_json(state_cache), media_type="application/json")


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
