"""
src/api/routes/reports.py
Performance reports computed from the closed positions in the database.
"""
import asyncio
import csv
import io
from collections import OrderedDict
from datetime import datetime
from typing import Any, Dict, List, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from src.api.auth import verify_token_durable as verify_token
from src.api.routes.monitor import state_cache
from src.api.routes.orders import get_orders, position_row
from src.core.clock import IST
from src.storage.pdf_report import generate_backup_pdf
from src.storage.repository import PositionRepository
from src.storage.retention import ActiveTradeError, DEFAULT_RETENTION_DAYS, purge_all_closed_history, purge_old_history
from src.storage.session import AsyncSessionLocal

router = APIRouter(prefix="/api/reports", tags=["Reports"], dependencies=[Depends(verify_token)])


class DeleteHistoryRequest(BaseModel):
    mode: Literal["older_than_15_days", "all"] = "older_than_15_days"
    include_events: bool = True


def compute_summary(closed: List[Dict[str, Any]]) -> Dict[str, Any]:
    """`closed` must be in chronological order."""
    total = len(closed)
    wins = [p for p in closed if p["net_pnl"] > 0]
    losses = [p for p in closed if p["net_pnl"] <= 0]
    gross_win = sum(p["net_pnl"] for p in wins)
    gross_loss = abs(sum(p["net_pnl"] for p in losses))
    if gross_loss > 0:
        profit_factor = gross_win / gross_loss
    else:
        profit_factor = 0.0 if gross_win == 0 else None          # None = no losing trades (infinite)

    # equity curve by day + max drawdown on the cumulative NET curve (peak-to-trough)
    daily: "OrderedDict[str, float]" = OrderedDict()
    for p in closed:
        daily[p["date"]] = daily.get(p["date"], 0.0) + p["net_pnl"]
    curve, cum, peak, max_dd = [], 0.0, 0.0, 0.0
    for d, pnl in daily.items():
        cum += pnl
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
        curve.append({"date": d, "pnl": round(pnl, 2), "cumulative": round(cum, 2)})

    ce = [p for p in closed if p["symbol"].endswith("CE")]
    pe = [p for p in closed if p["symbol"].endswith("PE")]
    return {
        "metrics": {
            "total_trades": total, "winning_trades": len(wins), "losing_trades": len(losses),
            "win_rate_pct": round(len(wins) / total * 100, 1) if total else 0.0,
            "profit_factor": round(profit_factor, 2) if profit_factor is not None else None,
            "gross_pnl": round(sum(p["gross_pnl"] for p in closed), 2),
            "total_charges": round(sum(p["charges"] for p in closed), 2),
            "net_pnl": round(sum(p["net_pnl"] for p in closed), 2),
            "max_drawdown": round(max_dd, 2),
        },
        "breakdown": {
            "ce_count": len(ce), "ce_pnl": round(sum(p["net_pnl"] for p in ce), 2),
            "pe_count": len(pe), "pe_pnl": round(sum(p["net_pnl"] for p in pe), 2),
        },
        "equity_curve": curve,
    }


async def _closed() -> List[Dict[str, Any]]:
    async with AsyncSessionLocal() as s:
        return [position_row(p) for p in await PositionRepository.list_closed(s)]


@router.get("/summary")
async def get_performance_summary():
    return compute_summary(await _closed())


@router.get("/export-csv")
async def export_trades_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Trade ID", "Date", "Symbol", "Quantity", "Entry Price", "Exit Price", "Entry Time", "Exit Time",
                     "Exit Reason", "Gross PnL (INR)", "Charges (INR)", "Net PnL (INR)"])
    for p in await _closed():
        writer.writerow([p["id"], p["date"], p["symbol"], p["quantity"], p["entry_price"], p["exit_price"],
                         p["entry_time"], p["exit_time"], p["exit_reason"], p["gross_pnl"], p["charges"], p["net_pnl"]])
    return Response(content=output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=tradebot_records.csv"})


@router.get("/export-pdf")
async def export_backup_pdf():
    closed = await _closed()
    summary = compute_summary(closed)
    orders = await get_orders()
    now = datetime.now(IST)
    pdf_bytes = await asyncio.to_thread(generate_backup_pdf, summary, closed, orders, now)
    filename = f"tradebot_backup_{now.strftime('%Y-%m-%d_%H%M%S')}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.post("/delete")
async def delete_history(payload: DeleteHistoryRequest):
    async with AsyncSessionLocal() as s:
        if payload.mode == "older_than_15_days":
            deleted = await purge_old_history(s, retain_days=DEFAULT_RETENTION_DAYS)
        else:
            try:
                deleted = await purge_all_closed_history(s, include_events=payload.include_events)
            except ActiveTradeError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
            if payload.include_events:
                state_cache["event_journal"] = []
    return {"status": "SUCCESS", "mode": payload.mode, "deleted": deleted}
