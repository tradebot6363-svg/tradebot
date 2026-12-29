"""
src/storage/pdf_report.py
Zero-dependency PDF 1.4 generator for TradeBot performance, closed positions, and orders backup.
"""
from datetime import datetime
from typing import Any, Dict, List
import zlib


def _pdf_escape(text: str) -> str:
    safe = "".join(ch if 32 <= ord(ch) <= 126 else "?" for ch in str(text))
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_pdf_bytes(pages_lines: List[List[str]]) -> bytes:
    """Render monospaced/clean text pages into a valid multi-page A4 PDF."""
    objects: List[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")  # placeholder 1
    pages_id = add_obj(b"")    # placeholder 2
    font_regular_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>")
    font_bold_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold >>")

    page_ids: List[int] = []
    for page_idx, lines in enumerate(pages_lines, start=1):
        stream_parts = [b"BT\n"]
        y = 805
        for idx, line in enumerate(lines):
            font_ref = b"/F2" if (idx == 0 and page_idx == 1) or line.startswith("===") or line.startswith("---") else b"/F1"
            size = 11 if (idx == 0 and page_idx == 1) else 8
            stream_parts.append(f"{font_ref.decode()} {size} Tf\n1 0 0 1 32 {y} Tm\n({_pdf_escape(line)}) Tj\n".encode("latin-1"))
            y -= 13 if size == 11 else 11
        stream_parts.append(
            f"/F1 8 Tf\n1 0 0 1 32 24 Tm\n(Page {page_idx} of {len(pages_lines)}) Tj\nET\n".encode("latin-1")
        )
        raw_stream = b"".join(stream_parts)
        compressed = zlib.compress(raw_stream)
        content_id = add_obj(
            f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("latin-1")
            + compressed
            + b"\nendstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 {font_regular_id} 0 R /F2 {font_bold_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode("latin-1")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("latin-1")
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")

    chunks = [b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"]
    offsets = [0]
    for obj_num, body in enumerate(objects, start=1):
        offsets.append(sum(len(c) for c in chunks))
        chunks.append(f"{obj_num} 0 obj\n".encode("latin-1") + body + b"\nendobj\n")

    xref_offset = sum(len(c) for c in chunks)
    chunks.append(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        chunks.append(f"{off:010d} 00000 n \n".encode("latin-1"))
    chunks.append(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("latin-1")
    )
    return b"".join(chunks)


def generate_backup_pdf(
    summary: Dict[str, Any],
    closed_positions: List[Dict[str, Any]],
    orders: List[Dict[str, Any]],
    generated_at: datetime,
) -> bytes:
    """Build a multi-page PDF containing performance metrics, closed trades, and order ledger."""
    m = summary.get("metrics", {})
    b = summary.get("breakdown", {})
    pf = "INF" if m.get("profit_factor") is None else str(m.get("profit_factor", 0))

    lines: List[str] = [
        "TRADEBOT PERFORMANCE & ORDER LEDGER BACKUP",
        f"Generated (IST): {generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "=== PERFORMANCE SUMMARY ===",
        f"Total Trades : {m.get('total_trades', 0)}   Wins: {m.get('winning_trades', 0)}   Losses: {m.get('losing_trades', 0)}   Win Rate: {m.get('win_rate_pct', 0)}%",
        f"Profit Factor: {pf}   Max Drawdown: INR {m.get('max_drawdown', 0):.2f}",
        f"Gross PnL    : INR {m.get('gross_pnl', 0):.2f}   Charges: INR {m.get('total_charges', 0):.2f}   Net PnL: INR {m.get('net_pnl', 0):.2f}",
        f"CE Trades    : {b.get('ce_count', 0)} (INR {b.get('ce_pnl', 0):.2f})   |   PE Trades: {b.get('pe_count', 0)} (INR {b.get('pe_pnl', 0):.2f})",
        "",
        "=== CLOSED POSITIONS & REALIZED PNL ===",
        "Date       Symbol               Qty  Entry    Exit     Reason          Net PnL",
        "--------------------------------------------------------------------------------",
    ]
    if not closed_positions:
        lines.append("No closed positions recorded.")
    else:
        for p in closed_positions:
            lines.append(
                f"{str(p.get('date', '')):<10} "
                f"{str(p.get('symbol', ''))[:20]:<20} "
                f"{str(p.get('quantity', '')):>3}  "
                f"{float(p.get('entry_price') or 0):>7.2f}  "
                f"{float(p.get('exit_price') or 0):>7.2f}  "
                f"{str(p.get('exit_reason', ''))[:14]:<14} "
                f"{float(p.get('net_pnl') or 0):>9.2f}"
            )

    lines.extend([
        "",
        "=== ORDERS LEDGER ===",
        "Date       Time     Purpose   Symbol               Side Qty Price    Status",
        "--------------------------------------------------------------------------------",
    ])
    if not orders:
        lines.append("No orders recorded.")
    else:
        for o in orders:
            px = f"{float(o['price']):>7.2f}" if o.get("price") is not None else "     --"
            lines.append(
                f"{str(o.get('date', '')):<10} "
                f"{str(o.get('time', '')):<8} "
                f"{str(o.get('purpose', ''))[:9]:<9} "
                f"{str(o.get('symbol', ''))[:20]:<20} "
                f"{str(o.get('side', ''))[:4]:<4} "
                f"{str(o.get('qty', '')):>3} "
                f"{px}  "
                f"{str(o.get('status', ''))[:14]}"
            )

    lines_per_page = 66
    pages = [lines[i : i + lines_per_page] for i in range(0, len(lines), lines_per_page)] or [["No data"]]
    return _build_pdf_bytes(pages)


def generate_pnl_statement_pdf(
    profile: Dict[str, Any],
    pnl: Dict[str, Any],
    generated_at: datetime,
) -> bytes:
    """Build a multi-page PDF of account profile and Daily / Weekly / Monthly P&L statements."""
    cards = pnl.get("cards", {})
    today = cards.get("today", {})
    week = cards.get("this_week", {})
    month = cards.get("this_month", {})
    all_time = cards.get("all_time", {})

    lines: List[str] = [
        "TRADEBOT PROFILE & PROFIT/LOSS STATEMENT BACKUP",
        f"Generated (IST): {generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "=== ACCOUNT PROFILE ===",
        f"Client Name  : {profile.get('client_name') or profile.get('username') or '--'}   User: {profile.get('username') or '--'}",
        f"Broker       : {profile.get('broker', '--')}   UCC: {profile.get('account_id_masked', '--')}   Mobile: {profile.get('mobile_masked', '--')}",
        f"Mode         : {profile.get('trade_mode', '--')}   Instrument: {profile.get('exchange', '--')} / {profile.get('underlying', '--')}   Lots: {profile.get('lots', '--')}",
        "",
        "=== P&L SUMMARY (INR) ===",
        f"Today      ({today.get('date', '--')}): {today.get('trades', 0)} trade(s) | Net: INR {float(today.get('net_pnl') or 0):.2f}",
        f"This Week  ({week.get('week_key', '--')}): {week.get('trades', 0)} trade(s) | Net: INR {float(week.get('net_pnl') or 0):.2f}",
        f"This Month ({month.get('month_label', '--')}): {month.get('trades', 0)} trade(s) | Net: INR {float(month.get('net_pnl') or 0):.2f}",
        f"All-Time   ({all_time.get('days', 0)} days, {all_time.get('trades', 0)} trades): Gross INR {float(all_time.get('gross_pnl') or 0):.2f} | Charges INR {float(all_time.get('charges') or 0):.2f} | Net INR {float(all_time.get('net_pnl') or 0):.2f}",
        "",
        "=== MONTHLY P&L STATEMENT (INR) ===",
        "Month               Days  Trades    Gross PnL     Charges      Net PnL",
        "--------------------------------------------------------------------------------",
    ]
    monthly = pnl.get("monthly", [])
    if not monthly:
        lines.append("No monthly P&L records.")
    else:
        for row in monthly:
            lines.append(
                f"{str(row.get('month_label', ''))[:18]:<18}  "
                f"{int(row.get('days', 0)):>4}  "
                f"{int(row.get('trades', 0)):>6}  "
                f"{float(row.get('gross_pnl') or 0):>11.2f}  "
                f"{float(row.get('charges') or 0):>10.2f}  "
                f"{float(row.get('net_pnl') or 0):>11.2f}"
            )

    lines.extend([
        "",
        "=== WEEKLY P&L STATEMENT (INR) ===",
        "Week       Range                   Days  Trades   Gross PnL    Charges     Net PnL",
        "--------------------------------------------------------------------------------",
    ])
    weekly = pnl.get("weekly", [])
    if not weekly:
        lines.append("No weekly P&L records.")
    else:
        for row in weekly:
            rng = f"{row.get('week_start', '')}..{row.get('week_end', '')}"
            lines.append(
                f"{str(row.get('week_key', ''))[:9]:<9}  "
                f"{rng[:22]:<22}  "
                f"{int(row.get('days', 0)):>4}  "
                f"{int(row.get('trades', 0)):>6}  "
                f"{float(row.get('gross_pnl') or 0):>10.2f}  "
                f"{float(row.get('charges') or 0):>9.2f}  "
                f"{float(row.get('net_pnl') or 0):>10.2f}"
            )

    lines.extend([
        "",
        "=== DAILY P&L STATEMENT (INR) ===",
        "Date        Trades      Gross PnL       Charges        Net PnL",
        "--------------------------------------------------------------------------------",
    ])
    daily = pnl.get("daily", [])
    if not daily:
        lines.append("No daily P&L records.")
    else:
        for row in daily:
            lines.append(
                f"{str(row.get('date', '')):<10}  "
                f"{int(row.get('trades', 0)):>6}  "
                f"{float(row.get('gross_pnl') or 0):>13.2f}  "
                f"{float(row.get('charges') or 0):>12.2f}  "
                f"{float(row.get('net_pnl') or 0):>13.2f}"
            )

    lines_per_page = 66
    pages = [lines[i : i + lines_per_page] for i in range(0, len(lines), lines_per_page)] or [["No data"]]
    return _build_pdf_bytes(pages)
