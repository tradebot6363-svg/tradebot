# TradeBot implementation revision — 2026-11-28

## Implemented in this revision

### Multi-position recovery and supervision
- `DayContext` now stores active positions in a dictionary keyed by durable position row ID.
- Startup reconciliation adopts every matching open SQL position when the broker snapshot is complete and the reconciler reports an exact tracked match.
- Each recovered position has its own risk manager, instrument, quote mark, SL order reference, exit retry state, and database row.
- The polling set preserves all open-position instruments, even when a contract is removed from the configurable strike pool.
- The engine supervises every adopted position each cycle.
- Manual square-off, kill-switch handling, daily-loss handling, and EOD square-off iterate over all managed positions.
- Aggregate daily-loss checks include the unrealized P&L of all managed positions.
- Telemetry now publishes `positions[]`; the legacy `position` field remains as a compatibility view of the first position.
- The dashboard's top-level position metric now summarizes the count and aggregate unrealized P&L.

### Partial exit snapshot accounting
- The order manager already persists cumulative fill deltas; the exit path now consumes those cumulative snapshots after a confirmed cancellation/terminal state.
- Cumulative fills are allocated idempotently using broker order ID + cumulative filled quantity.
- The position's residual quantity and realized gross/net P&L are updated transactionally with the allocation record.
- Entry brokerage is allocated pro-rata across original quantity; each distinct exit order's brokerage is charged once, while turnover-based charges are calculated on incremental filled quantity.
- Repeated snapshots do not apply the same cumulative fill twice.
- Broker residual quantity is compared with the quantity implied by the recorded fill allocation. Any disagreement blocks further automated protection changes and marks the account for reconciliation.
- Original entry quantity is preserved separately from remaining quantity for closed-position reporting.
- Existing SQLite databases receive an additive migration for `initial_quantity`.

## Safety boundaries

- The strategy still enforces its existing single-entry-per-day guard. This change restores and manages multiple already-open contracts; it does not increase strategy entry frequency or enable portfolio-level concurrent entry generation.
- Multi-position adoption is allowed only when broker and SQL positions reconcile exactly. Unknown, missing, duplicate, or mismatched contracts continue to fail closed.
- A recovered position whose protective stop cannot be verified/restored blocks entries.
- The partial-exit path is based on broker cumulative order-status snapshots, not a complete broker trade-book feed. It is not a substitute for per-trade-ID replay where the broker provides a trade book.
- The existing engine does not yet have a complete broker event ingestion/replay worker that reconstructs every order/trade event after arbitrary crashes.
- The engine lease is not yet a full fencing-token design checked before every broker order submission. A lease heartbeat alone is not equivalent to a hard fence against a paused/stale process.
- PostgreSQL multi-worker behavior, crash-injection recovery, and full browser-to-API integration tests have not been run.
- LIVE trading must remain disabled. Use PAPER mode only until all remaining release gates are passed.

## Validation performed
- Python compilation: passed.
- Dependency-light unit tests: multi-strike (19), risk (1), race arbiter (2), FSM (2), entry guard (5) passed.
- Full test collection is blocked in this environment by missing `pyotp`, `pyarrow`, and `aiosqlite`.
- Frontend production build was not run because `node_modules` is absent and registry access is not available in this environment.
- No broker account, live order, exchange stop-loss, or production deployment test was performed.

## Remaining production release gates
1. Add broker-specific trade-book/history methods and durable event ingestion with stable broker trade IDs.
2. Replay unapplied broker events transactionally on startup before the engine is allowed to enter a tradable state.
3. Implement lease fencing tokens and require a current owner/fence validation immediately before every order submit/modify/cancel.
4. Complete partial-fill accounting against trade IDs and reconcile commissions/charges using actual broker charge reports.
5. Add PostgreSQL concurrency tests for sessions, rate limits, event inbox, position allocation, and engine ownership.
6. Add end-to-end frontend/backend tests and crash-injection tests for entry, SL replacement, partial exit, restart, kill switch, and EOD.
