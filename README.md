# TradeBot

NSE options trading application with a React/Vite dashboard and Python/FastAPI backend.

## Repository layout

- `frontend/` — React + Vite dashboard
- `backend/src/` — API, broker adapters, strategy engine, risk and execution
- `backend/config/` — runtime configuration
- `backend/data/` — local runtime data (never commit account secrets)
- `backend/tests/` — automated tests
- `docs/` — architecture and release documentation
- `run_bot.bat` / `run_bot.ps1` — Windows launchers

## First-time setup and normal startup (Windows)\n\n1. Install Python 3.11+, Node.js 22 LTS (22.12+), and Git if needed.\n2. Run `setup_windows.bat` once from the extracted project folder. This creates the Python virtual environment, installs backend dependencies, installs the exact frontend dependencies from `pnpm-lock.yaml`, and builds React.\n3. Copy/edit `backend\\.env` and configure broker credentials locally. Never paste credentials into chat.\n4. Run `run_bot.bat`. It rebuilds React and starts FastAPI, the trading engine, WebSocket telemetry, and the dashboard in one process.\n5. Open `http://127.0.0.1:8000` (not `/docs`). Check `http://127.0.0.1:8000/api/health`; `dashboard_mode` should be `full`.\n\nIf the frontend build fails, the launcher stops instead of silently starting API-only mode.\n\n## Manual development setup (Windows PowerShell)

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .[dev]
Copy-Item .env.example .env
# Edit .env locally; never send API keys, passwords, PINs or TOTP secrets in chat.
cd ..\frontend
npm install
npm run build
cd ..\backend
python -m src.main
```

Open `http://127.0.0.1:8000` and sign in with `ADMIN_USERNAME` / `ADMIN_PASSWORD`. Keep the service bound to localhost unless it is placed behind an authenticated TLS reverse proxy.

## Trading safety

This repository is a development / paper-trading candidate, not a broker-certified or exchange-approved product. Live execution remains deliberately blocked pending broker-side validation, exchange-compliant order types, partial-fill and ambiguous-submit reconciliation, static-IP and retail-algo requirements, strategy sign-off, and supervised paper/live validation. Do not use real funds based solely on a passing unit test.

## Linux/macOS one-command startup

```bash
chmod +x start.sh
./start.sh
```

The script creates the backend virtual environment, installs backend dependencies, installs the locked pnpm frontend dependencies, builds the dashboard, initializes the SQL schema, and starts the API and engine in one process. Set broker credentials in `backend/.env` before using broker market data. PAPER is the default.

## SQL database and cloud deployment

- SQLAlchemy schema: `backend/src/storage/models.py`.
- Schema initialization and additive SQLite migrations: `backend/src/storage/session.py`.
- Persistence design and table inventory: `docs/DATABASE_AND_PERSISTENCE.md`.
- Render Docker deployment: `Dockerfile` + `render.yaml`; health check uses `/api/health/ready`.
- Render persistent SQLite database: `/var/data/tradebot.db` on the attached disk.
- The active CE/PE pool is stored in SQL table `strike_pool_state`; `backend/data/strike_pool.json` is only a recovery/export copy and legacy import source.

Run one Render instance only with SQLite. Do not horizontally scale this service. Keep PAPER mode until broker order/position reconciliation and restart recovery are implemented and verified.

## Production engineering review

See `docs/PRODUCTION_ENGINEERING_REVIEW_2026-11-26.md` for the changes, validation performed, limitations and remaining release gates. This candidate remains PAPER-only and is not approved for live trading.
