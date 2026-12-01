# Database and Persistence

## Supported databases

- SQLite with `sqlite+aiosqlite://` is supported for local development, `PAPER` testing and one process only.
- PostgreSQL with `postgresql+asyncpg://` is the recommended production database. The application also normalizes Render's `postgresql://` and `postgres://` connection strings to asyncpg.
- Unsupported schemes are rejected during configuration startup.

## Configuration

Local SQLite:

```env
DATABASE_URL=sqlite+aiosqlite:///data/tradebot.db
TRADE_MODE=PAPER
```

PostgreSQL:

```env
DATABASE_URL=postgresql+asyncpg://tradebot_user:REPLACE_ME@127.0.0.1:5432/tradebot
TRADE_MODE=PAPER
```

Environment variables override `.env`. Database credentials are never printed by the application.

## Schema

SQLAlchemy metadata is in `backend/src/storage/models.py`. Alembic migrations are in `backend/alembic/versions/`. Tables:

- `settings_versions`: versioned strategy/risk settings.
- `strike_pool_state`: authoritative strike-pool JSON.
- `trading_sessions`: process/session lifecycle.
- `daily_snapshots`: resolved daily instrument snapshot.
- `market_open_prices`: NSE open capture.
- `condition_evaluations`: condition audit trail.
- `signals`: generated/arbitrated signals.
- `orders`: idempotent order intents and broker order IDs.
- `fills`: individual broker trade fills.
- `positions`: open/closed positions, original and residual quantity.
- `pnl_daily`: daily P&L totals.
- `events_log`: operational events.
- `alerts`: notification state.
- `kill_switch_log`: kill-switch audit.
- `auth_sessions`: browser session revocation.
- `login_attempts`: atomic login limiter buckets.
- `engine_leases`: database fencing leases.
- `broker_events`: durable broker event inbox.
- `position_exit_allocations`: append-only partial exit allocations.

## Create and upgrade

Fresh PostgreSQL database:

```powershell
cd backend
$env:DATABASE_URL="postgresql+asyncpg://..."
python -m alembic -c alembic.ini upgrade head
```

Fresh/local SQLite:

```powershell
cd backend
$env:DATABASE_URL="sqlite+aiosqlite:///data/tradebot.db"
python -m alembic -c alembic.ini upgrade head
python -m pytest tests/unit -q
```

Migration downgrade is non-destructive and `base`/historical drop operations must not be used against production trading data.

## Backup

SQLite:

```powershell
cd backend
python scripts\backup_sqlite.py
```

PostgreSQL:

```powershell
pg_dump --format=custom "$env:DATABASE_URL" > tradebot-backup.dump
```

Restore only in a controlled maintenance window:

```powershell
createdb tradebot_restore
pg_restore --dbname=tradebot_restore tradebot-backup.dump
```

## SQLite to PostgreSQL

1. Stop the engine and back up SQLite.
2. Create and migrate the PostgreSQL target:
   ```powershell
   cd backend
   python -m alembic -c alembic.ini upgrade head
   python scripts\sqlite_to_postgres.py --sqlite data\tradebot.db --postgres-dsn "postgresql://user:REPLACE_ME@host:5432/tradebot" --report sqlite_to_postgres_report.json
   ```
3. Review the JSON report. Any `verified=false` result is a migration failure; do not start trading.
4. Set `DATABASE_URL` to the PostgreSQL asyncpg URL and restart.

The utility opens SQLite read-only and never deletes or modifies it.

## Deployment and recovery

- PostgreSQL is required for multi-process production. SQLite must be one process only.
- Engine startup runs migrations before the engine becomes healthy. Migration or database health failure prevents trading readiness.
- PostgreSQL pool pre-ping and recycling are enabled. SQLite enables WAL, foreign keys and a busy timeout.
- On database disconnect, transactions roll back and reconciliation must be repeated before new entries.
- After PostgreSQL/engine restart, replay broker events, reconcile orders/positions, verify stop-losses and acquire the fenced engine lease.

No real LIVE credentials or LIVE trading are enabled by this implementation.
