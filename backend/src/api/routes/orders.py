"""
src/api/routes/orders.py
Orders ledger and position history, read from the database (real broker order ids, real fills).
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends

from src.api.auth import verify_token_durable as verify_token
from src.api.routes.monitor import state_cache
from src.storage.repository import OrderRepository, PositionRepository
from src.storage.session import AsyncSessionLocal
from src.core.clock import IST

router = APIRouter(prefix="/api/orders", tags=["Orders"], dependencies=[Depends(verify_token)])


def _f(x) -> Optional[float]:
    return float(x) if x is not None else None


def _order_time_ist(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    # Order submission timestamps come from the database clock. SQLite stores
    # CURRENT_TIMESTAMP without an offset and defines it as UTC.
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%H:%M:%S")


@router.get("/list")
async def get_orders(trading_date: Optional[str] = None):
    async with AsyncSessionLocal() as s:
        rows = await OrderRepository.list_orders(s, trading_date)
    out: List[Dict[str, Any]] = []
    for o in rows:
        ts = o.submitted_at
        out.append({
            "order_id": o.broker_order_id or f"(not acknowledged) {o.idempotency_key}",
            "date": o.trading_date, "time": _order_time_ist(ts),
            "symbol": o.instrument_symbol, "side": o.side, "type": o.order_type, "qty": o.quantity,
            "price": _f(o.limit_price), "trigger_price": _f(o.trigger_price),
            "status": o.status, "purpose": o.order_purpose,
        })
    return out


def position_row(p) -> Dict[str, Any]:
    return {
        "id": p.id, "date": p.trading_date, "symbol": p.symbol, "quantity": (p.initial_quantity or p.quantity),
        "original_quantity": int(p.initial_quantity or p.quantity),
        "residual_quantity": int(p.quantity),
        "entry_price": _f(p.entry_price), "exit_price": _f(p.exit_price),
        "entry_time": p.entry_time.strftime("%H:%M:%S") if p.entry_time else "",
        "exit_time": p.exit_time.strftime("%H:%M:%S") if p.exit_time else "",
        "exit_reason": p.exit_reason or "", "gross_pnl": _f(p.gross_pnl) or 0.0,
        "charges": _f(p.charges) or 0.0, "net_pnl": _f(p.net_pnl) or 0.0, "status": p.status,
    }


@router.get("/positions")
async def get_all_positions():
    async with AsyncSessionLocal() as s:
        closed = await PositionRepository.list_closed(s)
        interrupted = await PositionRepository.list_interrupted(s)
    active = state_cache.get("positions") or ([state_cache["position"]] if state_cache.get("position") else [])
    return {"active": active, "closed": [position_row(p) for p in reversed(closed)],
            "interrupted": [position_row(p) for p in reversed(interrupted)]}
