"""
src/api/routes/profile.py
Account profile overview and permanent Daily / Weekly / Monthly P&L summaries in INR.
Preserved across 15-day history retention cleanups and manual closed-history deletes.
"""
import asyncio
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from config.settings import global_settings
from src.api.auth import verify_token_durable as verify_token
from src.api.routes.monitor import state_cache
from src.api.routes.settings import current_settings
from src.core.clock import IST
from src.engine.registry import get_engine
from src.storage.pdf_report import generate_pnl_statement_pdf
from src.storage.repository import PnLDailyRepository
from src.storage.retention import ActiveTradeError, DEFAULT_RETENTION_DAYS, purge_all_closed_history, purge_old_history
from src.storage.session import AsyncSessionLocal

router = APIRouter(prefix="/api/profile", tags=["Profile"], dependencies=[Depends(verify_token)])


class DeletePnlRequest(BaseModel):
    mode: Literal["older_than_15_days", "all"] = "older_than_15_days"


def _mask_identifier(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        return "Not configured"
    if len(cleaned) <= 3:
        return "*" * len(cleaned)
    return f"{cleaned[:2]}{'*' * max(2, len(cleaned) - 4)}{cleaned[-2:]}"


def _mask_phone(value: str) -> str:
    cleaned = (value or "").strip().replace(" ", "")
    if not cleaned:
        return "Not configured"
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) < 6:
        return "*" * len(cleaned)
    prefix = "+91" if cleaned.startswith("+91") or len(digits) == 10 else ""
    return f"{prefix}{'*' * max(4, len(digits[-10:]) - 4)}{digits[-4:]}"


def _active_account_id() -> str:
    broker = global_settings.BROKER_TYPE.upper()
    if broker == "KOTAKNEO":
        return global_settings.KOTAKNEO_UCC
    if broker == "ANGELONE":
        return global_settings.ANGELONE_CLIENT_ID
    if broker == "KITE":
        return global_settings.KITE_USER_ID
    return ""


def _active_mobile_number() -> str:
    if global_settings.BROKER_TYPE.upper() == "KOTAKNEO":
        return global_settings.KOTAKNEO_MOBILE_NUMBER
    return ""


def _broker_client_name() -> Optional[str]:
    engine = get_engine()
    if engine is None:
        return None
    broker = getattr(engine, "broker", None)
    for candidate in (broker, getattr(broker, "data_source", None) if broker is not None else None):
        sess = getattr(candidate, "_session", None) if candidate is not None else None
        name = getattr(sess, "greeting_name", None)
        if name and str(name).strip():
            return str(name).strip()
    return None


def _credentials_configured() -> bool:
    s = global_settings
    broker = s.BROKER_TYPE.upper()
    if broker == "KOTAKNEO":
        return all(bool(v.strip()) for v in (
            s.KOTAKNEO_API_KEY or s.KOTAKNEO_ACCESS_TOKEN,
            s.KOTAKNEO_UCC,
            s.KOTAKNEO_MOBILE_NUMBER,
            s.KOTAKNEO_MPIN,
            s.KOTAKNEO_TOTP_SECRET,
        ))
    if broker == "ANGELONE":
        return all(bool(v.strip()) for v in (
            s.ANGELONE_API_KEY,
            s.ANGELONE_CLIENT_ID,
            s.ANGELONE_PASSWORD,
            s.ANGELONE_TOTP_SECRET,
        ))
    if broker == "KITE":
        return bool(s.KITE_API_KEY.strip() and s.KITE_USER_ID.strip())
    return False


async def _fetch_available_margin() -> Optional[float]:
    engine = get_engine()
    broker = getattr(engine, "broker", None) if engine is not None else None
    source = getattr(broker, "data_source", None) if broker is not None else None
    target = broker
    if global_settings.TRADE_MODE == "PAPER" and source is not None:
        # In PAPER mode PaperBrokerAdapter.get_available_margin() returns simulated paper cash;
        # keep real broker margin optional if data_source supports it, else fall back to broker.
        target = broker
    if target is None or not callable(getattr(target, "get_available_margin", None)):
        return None
    try:
        margin = await asyncio.wait_for(target.get_available_margin(), timeout=2.5)
        return round(float(margin), 2) if margin is not None else None
    except Exception:
        return None


def summarize_pnl_periods(daily_rows: List[Dict[str, Any]], today: date) -> Dict[str, Any]:
    """Group daily P&L records into Daily, Weekly (Mon-Sun), Monthly, and summary cards."""
    ordered = sorted(daily_rows, key=lambda r: r["date"])

    week_buckets: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    month_buckets: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    for item in ordered:
        d = date.fromisoformat(item["date"])
        week_start = d - timedelta(days=d.weekday())
        week_end = week_start + timedelta(days=6)
        iso_year, iso_week, _ = d.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        wb = week_buckets.setdefault(week_key, {
            "week_key": week_key,
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "days": 0,
            "trades": 0,
            "gross_pnl": 0.0,
            "charges": 0.0,
            "net_pnl": 0.0,
        })
        wb["days"] += 1
        wb["trades"] += item["trades"]
        wb["gross_pnl"] = round(wb["gross_pnl"] + item["gross_pnl"], 2)
        wb["charges"] = round(wb["charges"] + item["charges"], 2)
        wb["net_pnl"] = round(wb["net_pnl"] + item["net_pnl"], 2)

        month_key = d.strftime("%Y-%m")
        mb = month_buckets.setdefault(month_key, {
            "month_key": month_key,
            "month_label": d.strftime("%B %Y"),
            "days": 0,
            "trades": 0,
            "gross_pnl": 0.0,
            "charges": 0.0,
            "net_pnl": 0.0,
        })
        mb["days"] += 1
        mb["trades"] += item["trades"]
        mb["gross_pnl"] = round(mb["gross_pnl"] + item["gross_pnl"], 2)
        mb["charges"] = round(mb["charges"] + item["charges"], 2)
        mb["net_pnl"] = round(mb["net_pnl"] + item["net_pnl"], 2)

    today_str = today.isoformat()
    today_row = next((r for r in ordered if r["date"] == today_str), None)
    cur_iso_year, cur_iso_week, _ = today.isocalendar()
    cur_week_key = f"{cur_iso_year}-W{cur_iso_week:02d}"
    cur_week = week_buckets.get(cur_week_key)
    cur_month_key = today.strftime("%Y-%m")
    cur_month = month_buckets.get(cur_month_key)
    cur_week_start = (today - timedelta(days=today.weekday())).isoformat()
    cur_week_end = (today - timedelta(days=today.weekday()) + timedelta(days=6)).isoformat()

    total_trades = sum(r["trades"] for r in ordered)
    total_gross = round(sum(r["gross_pnl"] for r in ordered), 2)
    total_charges = round(sum(r["charges"] for r in ordered), 2)
    total_net = round(sum(r["net_pnl"] for r in ordered), 2)
    winning_days = sum(1 for r in ordered if r["net_pnl"] > 0)
    losing_days = sum(1 for r in ordered if r["net_pnl"] < 0)

    return {
        "cards": {
            "today": {
                "date": today_str,
                "trades": today_row["trades"] if today_row else 0,
                "gross_pnl": today_row["gross_pnl"] if today_row else 0.0,
                "charges": today_row["charges"] if today_row else 0.0,
                "net_pnl": today_row["net_pnl"] if today_row else 0.0,
            },
            "this_week": {
                "week_key": cur_week_key,
                "week_start": cur_week["week_start"] if cur_week else cur_week_start,
                "week_end": cur_week["week_end"] if cur_week else cur_week_end,
                "trades": cur_week["trades"] if cur_week else 0,
                "gross_pnl": cur_week["gross_pnl"] if cur_week else 0.0,
                "charges": cur_week["charges"] if cur_week else 0.0,
                "net_pnl": cur_week["net_pnl"] if cur_week else 0.0,
            },
            "this_month": {
                "month_key": cur_month_key,
                "month_label": today.strftime("%B %Y"),
                "trades": cur_month["trades"] if cur_month else 0,
                "gross_pnl": cur_month["gross_pnl"] if cur_month else 0.0,
                "charges": cur_month["charges"] if cur_month else 0.0,
                "net_pnl": cur_month["net_pnl"] if cur_month else 0.0,
            },
            "all_time": {
                "days": len(ordered),
                "trades": total_trades,
                "gross_pnl": total_gross,
                "charges": total_charges,
                "net_pnl": total_net,
                "winning_days": winning_days,
                "losing_days": losing_days,
            },
        },
        "daily": list(reversed(ordered)),
        "weekly": list(reversed(list(week_buckets.values()))),
        "monthly": list(reversed(list(month_buckets.values()))),
    }


@router.get("/overview")
async def get_profile_overview(request: Request):
    async with AsyncSessionLocal() as s:
        await PnLDailyRepository.backfill_missing_dates(s)
        rows = await PnLDailyRepository.list_all(s)

    daily_rows = [
        {
            "date": r.trading_date,
            "trades": int(r.total_trades or 0),
            "gross_pnl": round(float(r.gross_pnl or 0), 2),
            "charges": round(float(r.total_charges or 0), 2),
            "net_pnl": round(float(r.net_pnl or 0), 2),
        }
        for r in rows
    ]
    today_ist = datetime.now(IST).date()
    pnl = summarize_pnl_periods(daily_rows, today_ist)
    available_margin = await _fetch_available_margin()

    open_positions = state_cache.get("positions") or (
        [state_cache["position"]] if state_cache.get("position") else []
    )
    open_unrealized = round(
        sum(float(p.get("unrealized_pnl") or 0.0) for p in open_positions if isinstance(p, dict)),
        2,
    )

    session_user = None
    try:
        session_user = request.session.get("username")
    except Exception:
        session_user = None

    return {
        "profile": {
            "username": session_user or global_settings.ADMIN_USERNAME,
            "client_name": _broker_client_name(),
            "mobile_masked": _mask_phone(_active_mobile_number()),
            "broker": global_settings.BROKER_TYPE.upper(),
            "trade_mode": global_settings.TRADE_MODE,
            "account_id_masked": _mask_identifier(_active_account_id()),
            "credentials_configured": _credentials_configured(),
            "exchange": current_settings.get("exchange", global_settings.strategy.exchange),
            "underlying": current_settings.get("underlying", global_settings.strategy.underlying),
            "lots": current_settings.get("lots", 1),
            "stop_loss_points": current_settings.get("stop_loss_points", 20.0),
            "target_points": current_settings.get("target_points", 40.0),
            "trigger_window_start": current_settings.get("trigger_window_start", "09:15"),
            "trigger_window_end": current_settings.get("trigger_window_end", "09:20"),
            "fsm_state": state_cache.get("fsm_state", "UNKNOWN"),
            "available_margin_inr": available_margin,
            "open_unrealized_pnl": open_unrealized,
            "open_positions_count": len(open_positions),
            "server_time_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
        },
        "pnl": pnl,
    }


@router.get("/pnl/export-pdf")
async def export_pnl_pdf(request: Request):
    overview = await get_profile_overview(request)
    now = datetime.now(IST)
    pdf_bytes = await asyncio.to_thread(
        generate_pnl_statement_pdf, overview["profile"], overview["pnl"], now
    )
    filename = f"tradebot_pnl_statement_{now.strftime('%Y-%m-%d_%H%M%S')}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.post("/pnl/delete")
async def delete_pnl_ledger(payload: DeletePnlRequest):
    now = datetime.now(IST)
    async with AsyncSessionLocal() as s:
        if payload.mode == "older_than_15_days":
            cutoff_date = (now.date() - timedelta(days=DEFAULT_RETENTION_DAYS)).isoformat()
            deleted = await purge_old_history(s, retain_days=DEFAULT_RETENTION_DAYS, now=now)
            deleted["pnl_daily"] = await PnLDailyRepository.delete_older_than(s, cutoff_date)
        else:
            try:
                deleted = await purge_all_closed_history(s, include_events=True, clear_pnl_ledger=True)
            except ActiveTradeError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
            state_cache["event_journal"] = []
    return {"status": "SUCCESS", "mode": payload.mode, "deleted": deleted}
