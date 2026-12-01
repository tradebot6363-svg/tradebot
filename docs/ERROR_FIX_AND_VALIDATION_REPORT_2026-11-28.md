# TradeBot error-fix and validation report — 2026-11-28

## Changes in this candidate

1. Fixed a runtime `NameError` in `backend/src/execution/reconciler.py`: `broker_positions` was referenced in status selection, logging and return payload before it was defined. It is now created from the canonical aggregated broker-position map.
2. Preserved raw broker position rows as `raw_broker_positions` for diagnostics while returning one net position per exchange/contract in `broker_positions`.
3. Added focused regression tests for a flat account, an untracked broker position and aggregation of multiple broker rows for the same contract.
4. Changed `backend/.env.example` to `APP_ENV=development` so a fresh local HTTP setup does not set Secure-only cookies. Production still enables Secure cookies through `SessionMiddleware`.
5. Replaced example secrets/password with explicit generation/configuration placeholders; production startup already rejects short/default secrets and weak admin passwords.
6. Clarified that Swagger docs are development-only in Windows launcher output.

## Validation actually performed

- Python compilation: all `.py` files under `backend/src` and `backend/config` compile successfully.
- Focused regression tests: `PYTHONPATH=.:src pytest -q tests/unit/test_reconciler_regressions.py` — 3 passed.
- Full pytest: blocked at collection by missing `pyotp` (`ModuleNotFoundError`). `aiosqlite` and `pyarrow` are also absent in the execution environment.
- Frontend dependency installation/build: blocked because Corepack could not download pnpm from `registry.npmjs.org` (DNS/network unavailable). No successful Vite production build is claimed.
- No real Angel One/Kite session, market feed, order placement, Render deployment or broker restart drill was performed.

## Known limitations not represented as fixed

- Engine restart adoption supports only one DB/broker position pair. Multiple positions remain fail-closed and require manual reconciliation; this avoids silently adopting an incomplete portfolio.
- Broker trade-event replay, durable cross-restart session revocation/rate limiting, complete partial-exit P&L allocation, and a durable single-engine lease remain release blockers.
- This build must remain PAPER-only. The code intentionally refuses LIVE mode.

## Local Windows runbook

1. Install Python 3.11+, Node.js 22.12+ and Corepack.
2. Run `setup_windows.bat`.
3. Edit `backend/.env`; keep `TRADE_MODE=PAPER`, set `APP_ENV=development`, generate unique `API_SECRET_KEY` and `SESSION_SECRET_KEY`, and set a strong local `ADMIN_PASSWORD`.
4. Configure Angel One credentials only if using Angel One as the PAPER market-data source. Paper mode simulates orders; it does not send broker orders.
5. Run `run_bot.bat`.
6. Open `http://127.0.0.1:8000` and sign in using the configured admin credentials.
7. Check `/api/health/live` and `/api/health/ready`. A healthy API does not mean the broker feed or strategy is trading-ready.

Do not enable LIVE trading. Passing these source-level checks is not a certification of execution safety.
