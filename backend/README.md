# TradeBot backend

FastAPI application and trading-engine runner for the TradeBot dashboard.

## Supported startup

Use the project-root `run_bot.bat` or `run_bot.ps1` launcher. These build the
React frontend and then execute `python -m src.main`, which initializes the
database, restores settings and strike pool, constructs the broker adapter,
registers and initializes the trading engine, and starts the API server and
engine loop in the same process.

Do not run `uvicorn src.main:app`: `src.main` is a runner module and does not
export an ASGI `app` object. The FastAPI application object is in
`src.api.app`, but launching that module directly does not initialize the
trading engine.

For development, build the frontend from `../frontend` and run the same
`python -m src.main` command from this directory.
