# Full Code Audit — Production Hardening Candidate

## Scope inspected

Reviewed the supplied production-hardening ZIP at source level across the React/Vite frontend, FastAPI routes, engine lifecycle, Angel One adapter, quote stream, strategy/risk modules, SQLAlchemy persistence, order execution, startup reconciliation, settings and launch scripts. The full test suite could not be collected in this environment because required Python packages (`pyotp`, `pyarrow`, `aiosqlite`) are absent and package installation is unavailable here.

## Changes made in this pass

1. Reorganized the repository into `frontend/`, `backend/`, `docs/`, and root Windows launchers.
2. Updated the FastAPI static frontend path for the new sibling-directory layout.
3. Moved `.env.example` beside the backend settings file, where Pydantic loads `.env`.
4. Added Windows launchers that start Uvicorn from the backend directory.
5. Kill-switch pending-entry handling now retains local order ownership until broker terminal status is confirmed. A fill racing with cancellation is adopted as a position and then handled by the kill loop.
6. The strategy-window entry cancellation path no longer clears pending state on an unconfirmed cancellation.
7. Kill-switch reset is blocked while a pending order, open position, or untracked broker position remains.
8. Python source compilation passes after restructuring.

## Critical issues still preventing live production use

### Execution and broker truth

- `OrderExecutionManager._submit` can retry a placement without a durable broker-side idempotency guarantee. A network timeout after broker acceptance can create duplicate orders if blindly retried.
- Fill persistence is only performed on a COMPLETE order status. Partial fills are not accumulated idempotently and are not reconciled into position quantity.
- Exit orders are currently MARKET orders. The current NSE retail-algo framework does not permit market/IOC algo orders; an approved, marketable-limit exit policy with tick rounding, price collars, retries, and residual-quantity tracking is required.
- An exit order that partially fills and then remains open is not correctly tracked as a residual position. Cancelling an exit after a partial fill must recompute remaining broker net quantity before restoring or resizing protection.
- Broker `get_positions()` currently returns an empty list on API errors, which is indistinguishable from a genuinely flat account. Reconciliation must distinguish API failure from a confirmed flat position and fail closed.
- `get_order_status()` maps a missing order-book row to OPEN. That is conservative for cancellation but does not distinguish propagation delay from unknown broker state; explicit UNKNOWN/UNCONFIRMED state and reconciliation policy are needed.
- Restart reconciliation only handles one matching position and can misclassify multiple symbols or partial/hedged positions. It does not comprehensively reconstruct every active order and fill.
- The adapter polls the order book; a broker order-update stream and durable event processing are still needed for lower-latency, race-safe order state.
- SL replacement after modify failure currently attempts cancel then replacement without proving cancellation terminal state before placing a new SL. This can create duplicate protective sells.
- A missing exchange SL currently falls back to software-only stop loss. For live mode, this must trigger a hard fail/urgent exit policy rather than silently continuing with software-only protection.

### Strategy and risk

- The supplied strategy PDF contains a contradiction between the page-1 bearish PE narrative and page-2 decision matrix. The matrix must be signed off as the authoritative rule before strategy tests can be considered final.
- Risk controls need scenario tests for partial fills, price gaps, stale quotes, reconnects, broker outages, rejected/modified/cancelled SLs, duplicate API requests, and daily-loss boundaries.
- Paper broker behavior must be validated against realistic order-book lifecycle states, including partial fill and cancel/fill races.

### API and operations

- The frontend control handlers currently do not consistently surface HTTP errors or network failures. The controls need loading/disabled states and must show broker-confirmed outcomes, not optimistic success.
- WebSocket client management and periodic status broadcast need load/disconnect tests.
- Production deployment still needs authenticated TLS termination, strict origin configuration, secret management, database backup/restore, structured log rotation, process supervision, monitoring/alerts, and disaster-recovery drills.
- Static-IP registration and retail-algo undertaking must be completed with the broker, and the broker must confirm the account/API key is eligible for the intended automated order flow.

## Validation performed

- Python `compileall` passed for backend source, config, and tests after the directory move.
- Full `pytest` collection was attempted but stopped on missing dependencies: `pyotp`, `pyarrow`, and `aiosqlite`.
- Attempted dependency installation, but package index/network access was unavailable in this environment.
- Frontend build and browser interaction tests were not run because node modules are not installed and package installation is unavailable.
- No Angel One account login, live market-data session, order placement, order cancellation, square-off, or real-account reconciliation was performed.

## Release decision

**NOT APPROVED FOR LIVE TRADING.** Keep `TRADE_MODE=PAPER` and the live-mode startup guard enabled. This archive is a source-level hardening candidate, not a broker certification, exchange approval, or proof of profitable/safe execution.

## Follow-up execution hardening pass (2026-11-24)

The following source changes were applied after the initial audit:

1. **Ambiguous order submissions:** transport exceptions during `place_order` persist the local order as `UNKNOWN`; the manager suppresses automatic resubmission. An unresolved idempotency key remains in the ledger and blocks the next matching exit attempt.
2. **Cumulative partial fills:** `sync_order` records incremental fill deltas from broker cumulative filled quantity and average price, rather than waiting for COMPLETE. Fill rows carry a cumulative quantity key to support idempotent replay in the single-engine-worker model.
3. **Partial entry:** a partially filled entry is cancelled for its unfilled remainder; only after terminal confirmation is the actual filled quantity adopted as a managed position.
4. **Exit policy:** exits use a marketable LIMIT price derived from a freshly fetched bid and instrument tick size, not a MARKET order. An unresolved exit blocks another submission.
5. **Exit residuals:** after a non-complete exit, the engine attempts cancellation, confirms terminal status, fetches broker positions, updates residual quantity, and restores stop protection. Uncertain state leaves the position locked.
6. **Stop-loss replacement:** a replacement SL is not submitted until the previous SL has broker-confirmed CANCELLED or REJECTED status. Exit processing also confirms the old SL is terminal before submitting another sell.
7. **Broker truth:** Angel One and Kite position-fetch errors raise exceptions rather than returning an empty list. Missing/unavailable order status is UNKNOWN.
8. **Restart reconciliation:** all relevant broker positions are compared with all local open positions. Any untracked, missing, multiple-position, or quantity mismatch blocks new trading. Broker API outage also blocks new entries.
9. **Strategy interpretation:** the code follows the PDF's explicitly titled **Decision Matrix Summary (page 2)**. Bullish = CE open/average above and PE open/average below; bearish = CE open/average below and PE open/average above. `dual_confirmation` is enabled by default and requires a fresh opposite-side tick.

### Remaining release blockers (do not remove live guard)

- A persistent broker order/trade-event ledger and replay-safe event ingestion across process crashes are still required. Cumulative snapshots are not a substitute for broker trade IDs in a multi-worker deployment.
- Partial exit fills still need a complete realized-P&L ledger allocating every exit fill and charges to the open lot. The current position row tracks residual quantity but does not allocate partial realized P&L correctly.
- Broker-specific LIMIT exit pricing needs controlled retries, price-band checks, and slippage/circuit-limit handling. A fixed buffer does not guarantee execution.
- Failed exchange SL placement needs an explicit emergency policy; software-side monitoring is not equivalent to exchange-side protection. Live mode remains blocked.
- SQLite single-process assumptions must be enforced; do not run multiple engine workers against one account/database. Existing deployment migrations and crash-injection tests remain required.
- Full suite could not be collected because `aiosqlite`, `pyarrow`, and `pyotp` are unavailable. No broker session or live order has been tested.

**Release decision remains: PAPER only.** These changes reduce known failure modes but do not constitute exchange certification, broker approval, or production live-trading validation.
