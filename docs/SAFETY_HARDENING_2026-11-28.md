# TradeBot safety hardening — 2026-11-28

## Implemented in this candidate

- Added durable SQL tables for browser sessions, login-attempt buckets, engine leases, immutable broker-event inbox records, and partial-exit allocations.
- Protected HTTP routes now validate browser sessions against the database. Logout persists revocation; WebSocket sessions are checked against the same durable record. The in-memory socket registry is retained only to close same-process sockets immediately.
- Login attempt buckets are stored in SQL and keyed by a SHA-256 digest rather than raw client/IP+username. The login route now atomically reserves each attempt with a SQLite/PostgreSQL UPSERT before credential verification, closing the previous check-then-increment race. Unsupported SQL dialects fail closed rather than silently using a racy fallback.
- Added a unique engine lease keyed by broker, a hashed account fingerprint, and PAPER/LIVE mode. The process renews the lease every 10 seconds; if renewal fails, it stops the engine and API. A second live owner is refused.
- Added idempotent broker-event inbox insertion keyed by broker/account/event ID.
- Added an atomic partial-exit allocation primitive keyed by broker/account/trade ID. It decrements residual quantity, accumulates realized gross/net P&L, and closes the position only when residual quantity reaches zero.
- Added regression tests for lease exclusivity, event deduplication, partial-exit accounting, durable session revocation, and login throttling.

## Critical integration work still required — do not enable LIVE

These are deliberately not represented as complete merely because their persistence primitives exist:

1. **Multiple open-position engine recovery is not completed.** `TradingEngine` still uses singular `DayContext.position`; quote monitoring, trailing SL, exit retries, EOD square-off, and state transitions are singular. The current engine must remain fail-closed when multiple open positions are found. A safe multi-position refactor must replace this with a keyed position collection and process every position independently through all risk/exit paths.
2. **Broker replay is not wired end-to-end.** Adapters currently expose snapshots/polling; the new inbox must be populated from normalized order/trade history, and an ordered replay worker must apply unprocessed events transactionally before trading resumes. Snapshot reconciliation remains mandatory after replay.
3. **Partial-exit primitive is not yet wired into the order manager/engine.** Existing complete-fill assumptions in exit handling must be replaced by trade-ID-based allocation, and protective SL quantity must be resized only after broker confirms the fill and old order terminal state. Until then partial fills require reconciliation/manual intervention.
4. **Login throttling still needs production deployment validation.** The login route now reserves attempts with a dialect-specific atomic UPSERT for SQLite/PostgreSQL. Validate concurrency on the actual production database, apply a trusted-proxy policy before using forwarded client IPs, add a second global/account-level bucket, and consider Redis Lua if the deployment requires high-volume rate limiting. Do not trust arbitrary X-Forwarded-For headers.
5. **Engine lease deployment assumptions:** lease is appropriate for one persistent SQL database shared by all candidate processes. For multi-host production, use PostgreSQL with tested row-lock/lease semantics; SQLite is for one host/one instance. Verify lease cleanup and forced-kill expiry under process-kill tests.
6. **Frontend/backend integration tests are not complete.** The frontend build and browser/API integration suite were not run in this environment. Existing frontend build requires pnpm dependencies; registry access was unavailable in the previous validation environment.

## Validation status

- Python syntax compilation: passed for backend source and tests.
- Focused regression tests: existing reconciler regression suite passed (3 tests).
- New durable-safety tests: added, but could not execute because `aiosqlite` is not installed in the validation environment. The new atomic login limiter test therefore remains unexecuted here.
- Full backend suite and frontend build: not verified in this run.
- No broker login, order placement, live feed, broker-history replay, crash-recovery drill, multi-position supervision test, or LIVE test was performed.

## Operating rule

Keep `TRADE_MODE=PAPER`. Do not treat API readiness as trading readiness. Any unknown broker position/order state, duplicate protective order, failed lease heartbeat, or replay/accounting discrepancy must lock new entries and require reconciliation. This candidate is a safety-hardening step, not a LIVE release.
