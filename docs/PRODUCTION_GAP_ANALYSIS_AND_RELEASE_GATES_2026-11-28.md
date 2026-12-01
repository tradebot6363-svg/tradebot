# TradeBot production gap analysis and release gates — 2026-11-28

## Scope

Reviewed the supplied `TradeBot_Safety_Hardening_2026-11-28.zip`: `TradingEngine`, `OrderExecutionManager`, `StartupReconciler`, SQL models/repositories, auth routes/middleware, broker interfaces/adapters, startup and tests. This is a source audit, not a broker certification.

## Changes in this revision

- Login now atomically reserves an attempt before password verification using SQLite/PostgreSQL `INSERT .. ON CONFLICT DO UPDATE`.
- Buckets use a SHA-256 digest of client host plus normalized username; raw client identifiers are not persisted.
- Unsupported SQL dialects fail closed instead of using a racy fallback.
- CSRF is checked before consuming a login attempt.
- Added a regression test for the atomic limit. It is syntax-checked but unexecuted because `aiosqlite` is unavailable here.

## Actual status and production implementation required

### 1. Multiple open-position automatic recovery — NOT IMPLEMENTED

`DayContext` stores one `position: Optional[ActivePosition]`. Quote monitoring, risk management, stop-loss, exit, kill switch, EOD and dashboard paths use that singular field. `_reconcile()` adopts only when exactly one local and one broker position exist. Multiple positions set the entry lock; they are not independently supervised.

Production design: replace singular state with a keyed collection using account, mode, exchange, instrument token/contract, product and strategy allocation. Track per-position entry lots, quantity, weighted average, realized P&L, charges, stop/target/trailing state and active orders. Every engine cycle must manage every position independently. Recover from immutable fills, then compare with broker positions and active orders. Preserve old contract identity through strike-pool changes. Unknown/unprotected positions block entries and trigger high-severity alerts.

### 2. Durable broker order/trade replay — PARTIAL STORAGE ONLY

`BrokerEvent` and `store_broker_event()` provide a deduplicated inbox. `IBrokerAdapter` has order book, positions and single-order status, but no normalized trade-history cursor/stream contract. There is no worker to ingest, claim, order, replay, checkpoint or retry inbox events. Snapshot reconciliation is not event replay.

Production design: add normalized order-history/trade-book methods with pagination and stable trade IDs; persist immutable raw and normalized events; ingest with overlap windows; process deterministically with a durable worker claim; apply event, fill, position mutation and processed marker in one transaction. Trade fills are immutable facts; order status is mutable and can arrive out of order. Replay first, fetch fresh broker snapshots again, compare quantities/orders, and only then unlock entries. Any ambiguity remains locked.

### 3. Complete partial-exit accounting — NOT INTEGRATED

`apply_partial_exit()` is a helper, but the active order manager uses cumulative order fill quantities and the normal `_exit()` path waits for complete order state. `_finalize_exit()` closes the whole local position. The helper is not connected to broker trade IDs in the actual execution lifecycle. Entry-side fees/taxes are not allocated across partial exits; caller-supplied exit charges alone are insufficient for final net P&L.

Production design: immutable fill ledger keyed by `(broker, account, trade_id)`; open quantity computed from signed entry fills minus exit fills; explicit FIFO or weighted-average cost policy; allocate entry fees proportionally and use actual broker charges/contract notes. After each exit fill reconcile residual broker quantity, then resize protective orders only after the previous order is confirmed terminal. Cancel/fill races and late fills must be covered. Mismatches freeze new orders.

### 4. Persistent login revocation — IMPLEMENTED WITH OPERATIONAL CAVEATS

Auth routes create/revoke `AuthSessionRecord`; protected HTTP routes use durable checks; WebSocket loop periodically checks durable validity. In-memory socket registry is an immediate same-process close optimization only. Validate across multiple workers, configure TLS/secrets/trusted proxies, and clean expired records.

### 5. Distributed rate limiting — ATOMIC SQL RESERVATION IMPLEMENTED; DEPLOYMENT VALIDATION REQUIRED

This revision uses atomic SQLite/PostgreSQL UPSERT. Validate concurrent behavior on the actual production DB. Add independent IP and account buckets, a global limit, trusted-proxy handling and monitoring. Never trust arbitrary forwarded-IP headers. Redis Lua is appropriate for high-volume edge limiting, but not as the authoritative trade ledger.

### 6. Single-engine ownership — LEASE IMPLEMENTED; NOT A COMPLETE FENCING GUARANTEE

Startup claims a broker/account/mode lease and heartbeats it; loss stops engine/API. This assumes all contenders share one durable database. SQLite WAL is a single-host design, not distributed coordination. A lease alone cannot prevent a paused/stale process from submitting an order after lease expiry.

Production design: PostgreSQL advisory lock or equivalent strong ownership plus monotonically increasing fencing epochs. Every order submission path verifies current owner/epoch immediately before submit. Test process kill, host pause, network partition, DB failover, clock skew and two competing instances. On lease loss stop entries, reconcile/cancel pending entries safely, and alert.

### 7. Frontend/backend integration testing — NOT COMPLETED

Required CI: backend unit/integration tests on SQLite and PostgreSQL; Angel One/Kite/Paper adapter contract tests; API auth/CSRF/revocation/WebSocket/settings/strike/order/health tests; deterministic fake-broker tests for partial fills, duplicate/delayed events, cancel/fill races, SL/manual-exit races, outages, stale feeds and multi-contract restart; crash injection between broker acknowledgement and DB commit; frontend production build; Playwright E2E for login, reconnect, positions, orders, kill switch and error states. `compileall` alone is not a release gate.

## Deployment recommendation

- Local single-host paper: SQLite WAL, one process, persistent DB, PAPER only.
- Multi-host production-like tests: PostgreSQL and one engine owner; API workers only after shared-session and fencing tests.
- Render with SQLite: one persistent-disk instance; do not horizontally scale the engine. For multi-instance use managed PostgreSQL and tested fencing.
- Vercel: static React frontend only, not the long-lived trading engine.

## Release decision

This codebase is not approved for LIVE trading. Keep `TRADE_MODE=PAPER`. Do not remove the LIVE refusal until all seven areas are integrated, tested with failure injection, verified with broker test facilities where available, and reviewed against current broker/API/regulatory requirements.
