"""
src/api/routes/settings.py
Strategy / risk parameters. Values are validated, versioned in the DB, restored on startup, and
snapshotted by the engine when the session starts at the open.
"""
import logging
import copy
import re
from datetime import datetime
from decimal import Decimal
from typing import Optional

import zoneinfo
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from config.settings import global_settings
from src.api.auth import verify_token_durable as verify_token
from src.api.routes.monitor import state_cache

logger = logging.getLogger("TradeBot.Settings")
router = APIRouter(prefix="/api/settings", tags=["Settings"], dependencies=[Depends(verify_token)])
IST = zoneinfo.ZoneInfo("Asia/Kolkata")

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
SESSION_STATES = {"INPUT_LOCKED", "PREPARING_SESSION", "CONNECTING_FEED", "WAITING_MARKET_OPEN", "CAPTURING_OPEN", "EVALUATING_TRIGGERS", "ORDER_SUBMITTED", "POSITION_ACTIVE", "MONITORING_EOD"}


class SettingsUpdateRequest(BaseModel):
    reference_ce_avg: Decimal = Field(..., gt=0)
    reference_pe_avg: Decimal = Field(..., gt=0)
    lots: int = Field(default=1, ge=1, le=10)
    stop_loss_points: Decimal = Field(default=Decimal("20.0"), gt=0)
    target_points: Decimal = Field(default=Decimal("40.0"), gt=0)
    summary: str = "User parameter update"
    # Legacy fields kept so older clients still validate; the strategy ignores them
    # (direction now comes from the live market open, strikes from the strike pool).
    reference_spot: Optional[Decimal] = None
    strike_rule: Optional[str] = None
    exchange: Optional[str] = Field(default="NFO", description="Exchange: NFO, BFO, NSE, BSE, MCX")
    underlying: Optional[str] = Field(default="NIFTY", description="Underlying index (NIFTY, BANKNIFTY, ...)")
    strike_step: Optional[int] = Field(default=50, ge=1)
    trigger_window_start: Optional[str] = Field(default="09:15")
    trigger_window_end: Optional[str] = Field(default="09:20")


current_settings = {
    "version": 0,
    "reference_ce_avg": 100.00,
    "reference_pe_avg": 95.00,
    "lots": 1,
    "stop_loss_points": float(global_settings.risk.stop_loss_points),
    "target_points": float(global_settings.risk.target_points),
    "exchange": global_settings.strategy.exchange,
    "underlying": global_settings.strategy.underlying,
    "strike_step": global_settings.strategy.strike_step,
    "trigger_window_start": global_settings.schedule.trigger_window_start,
    "trigger_window_end": global_settings.schedule.trigger_window_end,
    "last_updated": None,
}


def is_input_window_open(now=None) -> bool:
    """Parameters may be edited at any time; session-level locking is handled by SESSION_STATES."""
    return True


def get_params() -> dict:
    return dict(current_settings)


def _validate(p: SettingsUpdateRequest) -> None:
    for name in ("trigger_window_start", "trigger_window_end"):
        v = getattr(p, name)
        if v is not None and not _HHMM.match(v):
            raise HTTPException(status_code=422, detail=f"{name} must be HH:MM (24h), got {v!r}")
    start = (
        p.trigger_window_start
        if "trigger_window_start" in p.model_fields_set and p.trigger_window_start
        else current_settings["trigger_window_start"]
    )
    end = (
        p.trigger_window_end
        if "trigger_window_end" in p.model_fields_set and p.trigger_window_end
        else current_settings["trigger_window_end"]
    )
    if start >= end:
        raise HTTPException(status_code=422, detail="Trigger window start must be before its end")
    min_open = global_settings.schedule.market_open_time
    max_close = global_settings.schedule.auto_square_off_time
    if start < min_open:
        raise HTTPException(status_code=422, detail=f"Trigger window start must be at or after market open ({min_open})")
    if end > max_close:
        raise HTTPException(status_code=422, detail=f"Trigger window end must be at or before auto square-off ({max_close})")
    if p.lots > global_settings.risk.max_lots_cap:
        raise HTTPException(status_code=422, detail=f"lots exceeds the configured cap of {global_settings.risk.max_lots_cap}")
    if p.exchange and p.exchange.upper() not in {"NFO", "BFO", "NSE", "BSE", "MCX"}:
        raise HTTPException(status_code=422, detail="Unsupported exchange")


async def load_from_db() -> None:
    """Restore the latest saved parameter version after a restart (it used to reset to hard-coded values)."""
    from src.storage.repository import SettingsRepository
    from src.storage.session import AsyncSessionLocal
    async with AsyncSessionLocal() as s:
        v = await SettingsRepository.get_latest_version(s)
    if v is None:
        return
    current_settings.update({
        "version": v.version_number, "reference_ce_avg": float(v.reference_ce_avg),
        "reference_pe_avg": float(v.reference_pe_avg), "lots": v.lots,
        "stop_loss_points": float(v.stop_loss_value), "target_points": float(v.target_value),
        "exchange": v.exchange, "underlying": v.underlying, "strike_step": v.strike_step,
        "trigger_window_start": v.trigger_window_start, "trigger_window_end": v.trigger_window_end,
        "last_updated": v.created_at.isoformat() if v.created_at else None,
    })
    from src.api.routes import strikes
    strikes.sync_defaults_from_settings()


@router.get("/current")
async def get_current_settings():
    return {
        "settings": current_settings,
        "session_locked": state_cache.get("fsm_state") in SESSION_STATES,
        "input_window_open": True,
        "server_time_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
    }


@router.post("/update")
async def update_settings(payload: SettingsUpdateRequest, persist_db: bool = True):
    from src.api.routes import strikes
    from src.engine.registry import get_engine
    from src.engine.trading_engine import TradingEngine
    async with strikes._update_lock:
        engine = get_engine()
        if isinstance(engine, TradingEngine):
            async with engine._lock:
                return await _update_settings(payload, persist_db, lock_held=True)
        return await _update_settings(payload, persist_db)


async def _update_settings(payload, persist_db, lock_held=False):
    _validate(payload)
    proposed = dict(current_settings)
    proposed.update({
        "reference_ce_avg": float(payload.reference_ce_avg), "reference_pe_avg": float(payload.reference_pe_avg),
        "lots": payload.lots, "stop_loss_points": float(payload.stop_loss_points),
        "target_points": float(payload.target_points),
        "last_updated": datetime.now(IST).isoformat(),
    })
    if payload.exchange:
        proposed["exchange"] = payload.exchange.upper()
    if payload.underlying:
        proposed["underlying"] = payload.underlying.upper()
    if payload.strike_step:
        proposed["strike_step"] = payload.strike_step
    if "trigger_window_start" in payload.model_fields_set and payload.trigger_window_start:
        proposed["trigger_window_start"] = payload.trigger_window_start
    if "trigger_window_end" in payload.model_fields_set and payload.trigger_window_end:
        proposed["trigger_window_end"] = payload.trigger_window_end

    from src.api.routes import strikes
    from src.storage.repository import SettingsRepository, StrikePoolRepository
    from src.storage.session import AsyncSessionLocal
    import json

    from src.engine.registry import get_engine
    engine = get_engine()
    live_risk_or_sizing_only = (
        proposed["exchange"] == current_settings["exchange"]
        and proposed["underlying"] == current_settings["underlying"]
        and proposed["strike_step"] == current_settings["strike_step"]
        and proposed["reference_ce_avg"] == current_settings["reference_ce_avg"]
        and proposed["reference_pe_avg"] == current_settings["reference_pe_avg"]
        and not (
            proposed["trigger_window_start"] != current_settings["trigger_window_start"]
            or proposed["trigger_window_end"] != current_settings["trigger_window_end"]
        )
    )
    if engine and callable(getattr(engine, "pair_edits_blocked", None)) and engine.pair_edits_blocked():
        can_live_risk_edit = (
            live_risk_or_sizing_only
            and callable(getattr(engine, "risk_edits_allowed", None))
            and engine.risk_edits_allowed()
        )
        if not can_live_risk_edit:
            raise HTTPException(409, "Settings require a flat, reconciled engine")
    pool_payload = strikes._to_dict(strikes.pool_config, storage=True)
    pool_payload["strategy_version"] = "paired_v1"
    pool_payload["ce_default_average"] = proposed["reference_ce_avg"]
    pool_payload["pe_default_average"] = proposed["reference_pe_avg"]
    pool_payload["strike_step"] = proposed["strike_step"]
    # Existing saved pools may still be marked legacy. The running engine always
    # applies paired rules, so validate those same rules before committing settings.
    candidate_pool = copy.deepcopy(strikes.pool_config)
    candidate_pool.strategy_version = "paired_v1"
    pool_errors, _pool_warnings = candidate_pool.validate(int(proposed["strike_step"]))
    if pool_errors and persist_db:
        raise HTTPException(
            status_code=422,
            detail="Correct and apply the paired strike pool before saving settings: " + "; ".join(pool_errors),
        )

    window_changed = (
        proposed["trigger_window_start"] != current_settings["trigger_window_start"]
        or proposed["trigger_window_end"] != current_settings["trigger_window_end"]
    )

    saved = False

    async def save_settings() -> None:
        nonlocal saved
        if not persist_db:
            current_settings.update(proposed)
            strikes.sync_defaults_from_settings()
            saved = True
            return

        async with AsyncSessionLocal() as session:
            ver = await SettingsRepository.create_new_version(
                session=session, reference_spot=Decimal("0"),
                reference_ce_avg=payload.reference_ce_avg, reference_pe_avg=payload.reference_pe_avg,
                lots=payload.lots, stop_loss_value=payload.stop_loss_points, target_value=payload.target_points,
                change_summary=payload.summary, created_by="user", exchange=proposed["exchange"],
                underlying=proposed["underlying"], strike_selection_rule="POOL",
                strike_step=proposed["strike_step"],
                trigger_window_start=proposed["trigger_window_start"],
                trigger_window_end=proposed["trigger_window_end"],
                max_trades_per_day=1,
                commit=False)
            pool_row = await StrikePoolRepository.save(
                session, json.dumps(pool_payload, separators=(",", ":")), commit=False)
            await session.commit()
            saved = True
            proposed["version"] = ver.version_number
            proposed["strike_pool_version"] = pool_row.version
        current_settings.update(proposed)
        strikes.sync_defaults_from_settings()
        try:
            strikes.POOL_FILE.parent.mkdir(parents=True, exist_ok=True)
            strikes.POOL_FILE.write_text(json.dumps(pool_payload, indent=2), encoding="utf-8")
        except OSError:
            logger.exception("SQL settings committed, but legacy JSON export could not be refreshed")

    from src.engine.registry import get_engine
    engine = get_engine()
    window_applied_today = False
    params_applied_today = False
    try:
        if engine is not None and window_changed:
            window_applied_today = await engine.update_trigger_window(
                proposed["trigger_window_start"],
                proposed["trigger_window_end"],
                on_commit=save_settings,
                **({"lock_held": True} if lock_held else {}),
            )
        else:
            await save_settings()
        if engine is not None:
            apply_fn = getattr(engine, "apply_live_params", None)
            if callable(apply_fn):
                params_applied_today = await apply_fn(proposed, **({"lock_held": True} if lock_held else {}))
            pool_fn = getattr(engine, "apply_strike_pool", None)
            edits_blocked = callable(getattr(engine, "pair_edits_blocked", None)) and engine.pair_edits_blocked()
            if params_applied_today and callable(pool_fn) and not edits_blocked:
                await pool_fn(strikes.pool_config, **({"lock_held": True} if lock_held else {}))
    except Exception as update_err:
        from src.engine.trading_engine import TriggerWindowUpdateRejected, TriggerWindowValidationError
        if saved:
            if engine is not None and hasattr(engine, "_manual_entry_lock"):
                engine._manual_entry_lock = True
            logger.exception("Settings saved but runtime application failed; entries locked")
            raise HTTPException(status_code=500, detail="Settings were saved but runtime application failed; entries are locked pending reconciliation.") from update_err
        if isinstance(update_err, TriggerWindowValidationError):
            raise HTTPException(status_code=422, detail=str(update_err)) from update_err
        if isinstance(update_err, TriggerWindowUpdateRejected):
            raise HTTPException(status_code=409, detail=str(update_err)) from update_err
        logger.exception("Settings transaction failed before settings were committed")
        raise HTTPException(
            status_code=500,
            detail="Settings could not be saved; previous settings remain active.",
        ) from update_err

    if not persist_db:
        message = "Applied in memory (not persisted)"
        if window_changed:
            message += (
                " - trigger window applied to the active session; other strategy parameters use the current session snapshot."
                if window_applied_today
                else " - trigger window applies from the next session."
            )
        return {
            "status": "SUCCESS", "message": message,
            "version": current_settings["version"], "settings": current_settings,
        }

    locked = state_cache.get("fsm_state") in SESSION_STATES
    if params_applied_today:
        message = (
            f"Saved as version {current_settings['version']} - applied to the active session immediately"
            + (" (including trigger window)." if window_applied_today else ".")
        )
    elif window_changed:
        message = (
            f"Saved as version {current_settings['version']} - trigger window applied to the active session; "
            "other strategy parameters use the current session snapshot."
            if window_applied_today
            else f"Saved as version {current_settings['version']} - trigger window applies from the next session."
        )
    else:
        message = f"Saved as version {current_settings['version']}" + (
            " - applies from the NEXT session (an order or position is currently active)." if locked else "."
        )
    return {
        "status": "SUCCESS",
        "message": message,
        "version": current_settings["version"],
        "settings": current_settings,
    }

