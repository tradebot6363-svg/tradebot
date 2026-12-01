# Full-stack startup correction

## Root causes found in the delivered archive

1. `run_bot.bat` and `run_bot.ps1` invoked `uvicorn src.main:app`. That target is invalid:
   `src.main` is the orchestration runner and does not export an ASGI `app` object.
   It is responsible for loading persisted settings and strike-pool configuration,
   constructing the broker adapter, creating/registering/initializing `TradingEngine`,
   and running the engine loop alongside the API server.
2. The launch scripts did not build the React app. FastAPI serves the compiled
   dashboard from `frontend/dist`; when that directory was absent, the root route
   returned a placeholder page, which looked like API-only mode.
3. `backend/pyproject.toml` declared `readme = "README.md"`, but the backend
   README was absent from the archive. Editable package installation could fail.

## Changes

- Normal Windows launchers now build the React app from the frozen pnpm lockfile
  before starting the backend.
- They start the actual orchestrator with `python -m src.main`, not the invalid
  `uvicorn src.main:app` target.
- Startup aborts if the frontend cannot be installed/built; it does not silently
  leave the user in API-only mode.
- Added `setup_windows.bat` for first-time Python and frontend dependency setup.
- Added the missing `backend/README.md`.
- Added `/api/health` to report API, engine registration, frontend bundle status,
  and whether the process is running in full-dashboard or API-only/starting mode.
- If the frontend bundle is absent when starting manually, the root route now
  returns HTTP 503 with actionable setup instructions instead of a false-success
  placeholder.

## Windows usage

1. Install Python 3.11+, Node.js 22.12+ (or supported Node 20.19+), and ensure
   Corepack is available.
2. Run `setup_windows.bat` once.
3. Configure `backend/.env` locally. Keep `TRADE_MODE=PAPER`.
4. Run `run_bot.bat` or `run_bot.ps1`.
5. Open `http://127.0.0.1:8000`; check `/api/health` and verify
   `dashboard_mode` is `full`.

## Verification performed in this environment

- Python AST syntax check: all 74 backend Python files passed.
- Focused unit tests: 41 passed.
- Startup script contract: both launchers point to `python -m src.main`.
- `pyproject.toml` readme path exists.
- Frontend install/build could not be run here because package registry access
  failed (DNS/network unavailable). Run `setup_windows.bat` on the Windows
  machine with internet access to install the pinned dependencies and compile
  the dashboard.
- Full pytest collection could not run here because this environment lacks
  `pyarrow` and `aiosqlite` (and earlier optional test imports also need
  `pyotp`). The setup script installs declared project dependencies.

## Safety

This corrects the application startup path; it does not certify live trading.
Keep `TRADE_MODE=PAPER`. Validate broker authentication, market data, all API
routes, dashboard controls, order reconciliation, and a full paper trading day
before considering any live use.
