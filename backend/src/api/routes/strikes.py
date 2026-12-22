"""
src/api/routes/strikes.py
Backend for a configurable CE/PE strike pool (1–20 slots per side).
Offsets are in index POINTS from the session open (e.g. open 25,000 + CE 250 -> 25,250 CE).
"""
from decimal import Decimal
from typing import List, Literal, Optional
import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from config.settings import BASE_DIR, global_settings
from src.api.auth import verify_token_durable as verify_token
from src.api.routes.monitor import state_cache, append_event_log
from src.api.routes import settings as settings_routes
from src.api.routes.settings import current_settings
from src.core.conditions import InstrumentSide, OppositeAction
from src.core.multi_strike import StrikePoolConfig, StrikeSlot
from src.engine.registry import get_engine
from src.storage.session import AsyncSessionLocal
from src.storage.repository import StrikePoolRepository

logger = logging.getLogger("TradeBot.Strikes")
router = APIRouter(prefix="/api/strikes", tags=["Strikes"], dependencies=[Depends(verify_token)])

# States in which the pool is frozen (no tuning after the open: avoids look-ahead changes).


class SlotIn(BaseModel):
    offset_points: int = Field(..., ge=-2000, le=2000)
    average: Optional[Decimal] = Field(default=None, gt=0)
    enabled: bool = True


class StrikePoolIn(BaseModel):
    strategy_version: Literal["legacy", "paired_v1"] = "legacy"
    ce: List[SlotIn] = Field(..., min_length=1, max_length=20)
    pe: List[SlotIn] = Field(..., min_length=1, max_length=20)
    ce_default_average: Decimal = Field(..., gt=0)
    pe_default_average: Decimal = Field(..., gt=0)
    direction_deadband_points: Decimal = Field(default=Decimal("0"), ge=0)
    opposite_action: Literal["SKIP", "BUY_OPPOSITE"] = "SKIP"
    confirm_ticks: int = Field(default=2, ge=1, le=10)
    dual_confirmation: Literal[True] = True
    window_reference: Optional[Decimal] = Field(default=None, gt=0)


def _default_config() -> StrikePoolConfig:
    step = int(current_settings.get("strike_step", 50))
    return StrikePoolConfig(
        ce_slots=[StrikeSlot(InstrumentSide.CE, offset) for offset in (step, 0, -step)],
        pe_slots=[StrikeSlot(InstrumentSide.PE, offset) for offset in (step, 0, -step)],
        ce_default_average=Decimal(str(current_settings.get("reference_ce_avg", 100))),
        pe_default_average=Decimal(str(current_settings.get("reference_pe_avg", 95))),
        strategy_version="paired_v1",
    )


POOL_FILE = BASE_DIR / "data" / "strike_pool.json"
pool_config: StrikePoolConfig = _default_config()


def _to_dict(cfg: StrikePoolConfig, *, storage: bool = False) -> dict:
    encode = str if storage and cfg.strategy_version == "paired_v1" else float
    def slot(s: StrikeSlot) -> dict:
        return {"offset_points": s.offset_points,
                "average": encode(s.average) if s.average is not None else None,
                "enabled": s.enabled, "strike": s.strike, "symbol": s.symbol, "resolved": s.resolved}
    return {
        "strategy_version": cfg.strategy_version,
        "ce": [slot(s) for s in cfg.ce_slots],
        "pe": [slot(s) for s in cfg.pe_slots],
        "ce_default_average": encode(cfg.ce_default_average),
        "pe_default_average": encode(cfg.pe_default_average),
        "direction_deadband_points": float(cfg.direction_deadband_points),
        "opposite_action": cfg.opposite_action.value,
        "confirm_ticks": cfg.confirm_ticks,
        "dual_confirmation": cfg.dual_confirmation,
        "strike_step": current_settings.get("strike_step", 50),
    }


async def save_pool() -> int:
    """Persist pool to SQL first; JSON is retained only as a migration/export fallback."""
    POOL_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(_to_dict(pool_config, storage=True), separators=(",", ":"))
    async with AsyncSessionLocal() as session:
        row = await StrikePoolRepository.save(session, payload)
    # Keep a human-readable recovery copy; SQL remains authoritative.
    POOL_FILE.write_text(json.dumps(_to_dict(pool_config, storage=True), indent=2), encoding="utf-8")
    return row.version


async def load_pool() -> None:
    """Restore SQL state first, falling back to the legacy JSON file for migration."""
    global pool_config
    raw = None
    async with AsyncSessionLocal() as session:
        row = await StrikePoolRepository.load(session)
        if row is not None:
            raw = json.loads(row.config_json)
    if raw is None and POOL_FILE.exists():
        try:
            raw = json.loads(POOL_FILE.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("Could not read legacy strike-pool file: %s", exc)
    if raw is None:
        return
    try:
        d = raw
        avg = lambda v: Decimal(str(v)) if v is not None else None
        cfg = StrikePoolConfig(
            ce_slots=[StrikeSlot(InstrumentSide.CE, x["offset_points"], avg(x.get("average")), x["enabled"]) for x in d["ce"]],
            pe_slots=[StrikeSlot(InstrumentSide.PE, x["offset_points"], avg(x.get("average")), x["enabled"]) for x in d["pe"]],
            ce_default_average=Decimal(str(d["ce_default_average"])), pe_default_average=Decimal(str(d["pe_default_average"])),
            direction_deadband_points=Decimal(str(d["direction_deadband_points"])),
            opposite_action=OppositeAction(d["opposite_action"]), confirm_ticks=int(d["confirm_ticks"]),
            dual_confirmation=True, strategy_version=d.get("strategy_version", "legacy"))
        errors, _ = cfg.validate(int(current_settings.get("strike_step", 50)))
        if errors:
            logger.warning("Saved strike pool requires correction: %s", "; ".join(errors))
        pool_config = cfg
        current_settings["reference_ce_avg"] = float(cfg.ce_default_average)
        current_settings["reference_pe_avg"] = float(cfg.pe_default_average)
        # One-time migration from the old JSON-only persistence into SQL.
        if row is None:
            await save_pool()
    except Exception as exc:
        logger.error("Could not restore saved strike pool: %s", exc)
        raise


def sync_defaults_from_settings() -> None:
    """Called when the Parameters tab changes the default CE/PE averages."""
    pool_config.ce_default_average = Decimal(str(current_settings["reference_ce_avg"]))
    pool_config.pe_default_average = Decimal(str(current_settings["reference_pe_avg"]))


def get_pool_config() -> StrikePoolConfig:
    return pool_config


@router.get("")
async def get_strike_pool():
    import copy
    candidate = copy.deepcopy(pool_config)
    candidate.strategy_version = "paired_v1"
    errors, _ = candidate.validate(int(current_settings.get("strike_step", 50)))
    return {"pool": _to_dict(pool_config), "configuration_errors": errors, "locked": False,
            "live_edit_mode": "IMMEDIATE",
            "engine_running": get_engine() is not None}


_update_lock = asyncio.Lock()


@router.post("")
async def update_strike_pool(payload: StrikePoolIn):
    async with _update_lock:
        return await _update_pool(payload)


async def _update_pool(payload):
    global pool_config
    if global_settings.TRADE_MODE != "PAPER":
        raise HTTPException(409, "Paired strategy requires paper mode pending client approval")
    cfg = StrikePoolConfig(
        ce_slots=[StrikeSlot(InstrumentSide.CE, s.offset_points, s.average, s.enabled) for s in payload.ce],
        pe_slots=[StrikeSlot(InstrumentSide.PE, s.offset_points, s.average, s.enabled) for s in payload.pe],
        ce_default_average=payload.ce_default_average,
        pe_default_average=payload.pe_default_average,
        direction_deadband_points=payload.direction_deadband_points,
        opposite_action=OppositeAction(payload.opposite_action),
        confirm_ticks=payload.confirm_ticks,
        dual_confirmation=payload.dual_confirmation, strategy_version="paired_v1",
    )
    errors, warnings = cfg.validate(int(current_settings.get("strike_step", 50)))
    if errors:
        raise HTTPException(status_code=422, detail=errors)

    engine = get_engine()
    async def publish():
        global pool_config
        try:
            async with AsyncSessionLocal() as session:
                await StrikePoolRepository.save(session, json.dumps(_to_dict(cfg, storage=True), separators=(",", ":")))
        except Exception as exc:
            raise HTTPException(500, "Strike pool could not be persisted") from exc
        pool_config = cfg

    try:
        if engine is None:
            await publish()
        else:
            await engine.apply_strike_pool(cfg, publish=publish, window_reference=payload.window_reference)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc

    current_settings["reference_ce_avg"] = float(cfg.ce_default_average)
    current_settings["reference_pe_avg"] = float(cfg.pe_default_average)
    try:
        POOL_FILE.parent.mkdir(parents=True, exist_ok=True)
        POOL_FILE.write_text(json.dumps(_to_dict(cfg, storage=True), indent=2), encoding="utf-8")
    except OSError:
        logger.exception("SQL strike-pool update succeeded, but legacy JSON export failed")
    append_event_log("INFO", "SETTINGS", "STRIKE_POOL_UPDATED",
                     f"Paired paper settings applied | offsets {[s.offset_points for s in cfg.ce_slots]} | shared averages {[str(s.average) if s.average is not None else None for s in cfg.ce_slots]}")
    return {"status": "SUCCESS", "applied": "IMMEDIATE" if engine and engine.ctx and engine.ctx.open_captured else "CONFIG_ONLY",
            "warnings": warnings, "pool": _to_dict(cfg)}
