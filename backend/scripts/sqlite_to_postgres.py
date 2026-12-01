"""Controlled SQLite-to-PostgreSQL migration utility.

Original SQLite database is read-only. Target is inserted in one transaction.
Run after: alembic upgrade head against the target PostgreSQL database.
"""
import argparse, asyncio, json, sqlite3
from decimal import Decimal
from pathlib import Path
import asyncpg

TABLES = [
    "settings_versions", "strike_pool_state", "trading_sessions", "daily_snapshots",
    "market_open_prices", "condition_evaluations", "signals", "orders", "fills",
    "positions", "pnl_daily", "events_log", "alerts", "kill_switch_log",
    "auth_sessions", "login_attempts", "engine_leases", "broker_events",
    "position_exit_allocations",
]

async def migrate(sqlite_path: str, postgres_dsn: str) -> dict:
    sqlite_path = str(Path(sqlite_path).resolve())
    source = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    report = {"source": sqlite_path, "tables": {}, "verified": True, "errors": []}
    conn = await asyncpg.connect(postgres_dsn)
    try:
        async with conn.transaction():
            for table in TABLES:
                exists = source.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    continue
                rows = [dict(row) for row in source.execute(f'SELECT * FROM "{table}"').fetchall()]
                if not rows:
                    report["tables"][table] = {"copied": 0}
                    continue
                columns = list(rows[0].keys())
                placeholders = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
                sql = f'INSERT INTO "{table}" (' + ", ".join(f'"{c}"' for c in columns) + \
                      f') VALUES ({placeholders}) ON CONFLICT DO NOTHING'
                for row in rows:
                    values = [str(v) if isinstance(v, Decimal) else v for v in row.values()]
                    await conn.execute(sql, *values)
                target_count = await conn.fetchval(f'SELECT COUNT(*) FROM "{table}"')
                report["tables"][table] = {"copied": len(rows), "target_count": int(target_count)}
                if int(target_count) < len(rows):
                    report["verified"] = False
                    report["errors"].append(f"{table}: target count is lower than source rows")
        financial_tables = [t for t in ("orders", "fills", "positions", "pnl_daily") if t in report["tables"]]
        report["financial_tables"] = financial_tables
        return report
    finally:
        await conn.close()
        source.close()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sqlite", required=True)
    parser.add_argument("--postgres-dsn", required=True,
                        help="PostgreSQL DSN, for example postgresql://user:pass@host:5432/db")
    parser.add_argument("--report", default="sqlite_to_postgres_report.json")
    args = parser.parse_args()
    report = asyncio.run(migrate(args.sqlite, args.postgres_dsn))
    Path(args.report).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    if not report["verified"]:
        raise SystemExit(2)

if __name__ == "__main__":
    main()
