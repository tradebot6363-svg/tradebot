"""
src/api/routes/control.py
Emergency controls. Every endpoint acts on the live TradingEngine (cancels orders, sells the
position at the broker) - they no longer just edit a dashboard dictionary.
"""
import logging
from fastapi import APIRouter, Depends, HTTPException

from src.api.auth import verify_token_durable as verify_token
from src.engine.registry import get_engine

router = APIRouter(prefix="/api/control", tags=["Control"], dependencies=[Depends(verify_token)])
logger = logging.getLogger("TradeBot.Control")


def _engine():
    eng = get_engine()
    if eng is None:
        raise HTTPException(status_code=503, detail="Trading engine is not running")
    return eng


@router.post("/kill-switch")
async def trigger_kill_switch(reason: str = "Manual Emergency Kill-Switch Activated"):
    logger.critical("EMERGENCY KILL-SWITCH TRIGGERED: %s", reason)
    result = await _engine().kill_switch(reason)
    return {"status": result["status"], "actions": result["actions"],
            "action": "; ".join(result["actions"]) or "No tracked orders or positions.",
            "position_open": result["position_open"],
            "entry_order_unresolved": result["entry_order_unresolved"],
            "reconciliation_required": result["reconciliation_required"], "reason": reason}


@router.post("/reset-kill-switch")
async def reset_kill_switch():
    return await _engine().reset_kill_switch()


@router.post("/pause")
async def pause_trading():
    await _engine().pause()
    return {"status": "PAUSED", "message": "New entries are paused; any open position is still managed."}


@router.post("/resume")
async def resume_trading():
    if not await _engine().resume():
        return {"status": "BLOCKED", "message": "Cannot resume while the kill switch is active. Reset it first."}
    return {"status": "RUNNING", "message": "Entry evaluation resumed."}


@router.post("/square-off")
async def manual_square_off():
    return await _engine().manual_square_off()
