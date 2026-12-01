# One-process TradeBot startup

TradeBot has one production entrypoint: `python -m src.main` (run from `backend/`).
That entrypoint initializes SQL storage and settings, restores the strike pool,
constructs the broker adapter and TradingEngine, initializes the engine, then
starts the engine loop and the FastAPI server in the same asyncio process. FastAPI
serves the compiled React dashboard and API routes; it does not create a second engine.

Use `./start.sh` from the project root on Linux/macOS, `run_bot.bat` on Windows, or
the Docker/Render configuration in deployment. Do not start `uvicorn src.api.app:app`
directly for a full trading session: that bypasses engine construction and recovery.

The process now supervises both long-running tasks. If the engine exits unexpectedly,
the API/dashboard is stopped rather than remaining available in a misleading state.
The health endpoint reports engine readiness only while the engine loop is running.

This process layout is single-instance. Do not scale it horizontally. Keep PAPER mode
until broker authentication, market-data freshness, restart reconciliation and complete
order lifecycle tests have passed.
