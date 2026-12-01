# TradeBot production engineering review — 26 November 2026

## Executive status

**Status: HARDENED CANDIDATE — NOT APPROVED FOR LIVE TRADING.**

- The entrypoint now refuses `TRADE_MODE=LIVE` for both Angel One and Kite. A confirmation phrase cannot override the release gate.

The review and patch set addresses several confirmed correctness and security defects in the supplied archive. It does not establish broker certification, successful deployment, complete crash recovery, or safe real-money execution. The project must remain in PAPER mode until every release gate in this report is independently passed.

## Review method and five perspectives

1. **Production engineering:** startup/shutdown, failure containment, health/readiness, session security, observability, cloud topology.
2. **QA/testing:** Python syntax, focused unit tests, subscription failure injection, auth/session tests, frontend syntax transpilation, dependency-blocked integration tests.
3. **Product:** cockpit telemetry, emergency actions, settings, strike-pool editing, order/position visibility, reports, stale/error states.
4. **Architecture:** one engine owner, FastAPI gateway, broker adapter boundary, SQL persistence, WebSocket telemetry, single-instance deployment constraints.
5. **LLD:** cycle counters, entry interlocks, session/CSRF lifecycle, websocket lifecycle, subscription set reconciliation, settings transaction and order/position identity.

## Changes applied in this candidate

### 1. Engine progress and trading interlocks

- Added cycle-start/completion/success timestamps, cycle duration, broker quote-read latency, consecutive/total failures and last error type.
- Engine health now distinguishes process loop health from trading readiness.
- Three consecutive failed engine cycles lock new entries; a successful cycle clears this transient cycle-failure lock.
- A separate manual entry lock is available for unrecoverable configuration compensation failures and is not cleared by a successful cycle.
- Entry evaluation is gated by both engine failure locks.
- Feed health now considers the complete required subscription set rather than only the last tick received anywhere.
- Missing spot quote skips strategy evaluation for that cycle. Missing individual option quotes are skipped rather than evaluated from stale values.
- Telemetry includes stale symbols and last quote poll time.

**Important limitation:** the Angel One adapter consumes WebSocket V2 snapshots, but the engine polls the adapter for snapshots once per cycle. The snapshot API rejects ticks older than its configured maximum age. This is a streaming feed with snapshot polling, not a pure event-driven strategy callback. Market-data source timestamp validation, broker outage drills and real market-session validation remain release gates.

### 2. Authentication and browser API integration

- Removed the implicit loopback authentication bypass. Local browser access also requires sign-in.
- Added login, logout, current-session and CSRF-token endpoints.
- Browser sessions use a signed HttpOnly cookie with a dedicated `SESSION_SECRET_KEY`; the service Bearer `API_SECRET_KEY` is separate. Mutating cookie-authenticated requests require a CSRF header.
- Permanent API secret remains server-side and is accepted only as a Bearer credential for service clients; it is not placed in React code or WebSocket URLs.
- WebSocket handshakes validate session and origin. Logout revokes the active in-process session and closes its connected WebSockets.
- Long-lived WebSockets periodically revalidate session age/revocation; logout closes active sockets for that session.
- Added a five-attempt/15-minute in-process login limiter.
- Production startup refuses weak or reused session-signing/API secrets and default/short admin passwords. Production OpenAPI docs are disabled by default.
- Frontend API calls now send credentials and CSRF tokens. A login screen gates the dashboard; 401 responses return the UI to sign-in.
- WebSocket reconnect uses bounded exponential backoff, heartbeat messages and polling fallback; telemetry age/error is shown to the user.

**Important limitation:** sessions and login throttling are in process memory/stateless signed-cookie based. Revocation and throttling do not survive a process restart and are not shared across multiple instances. This deployment must remain single-instance; for multi-instance or multi-user production, replace this with persistent opaque sessions (or a managed identity provider), persistent revocation, distributed rate limiting and role-based authorization. The current shared admin account is not a multi-user identity system.

### 3. Health endpoints

- `/api/health/live` reports process/API liveness only.
- `/api/health/ready` and compatibility alias `/api/health` check the database, frontend bundle and recent engine loop progress; repeated engine failures cause readiness failure.
- Response separates `trading_ready` from application readiness. The service can be API-ready while trading is intentionally not ready (for example, before broker reconciliation or outside the trading session).
- Public health output avoids returning raw exception messages that may contain internal details.

### 4. Reconciliation

- Broker position rows are aggregated by exchange + contract identity instead of silently overwritten by a dict comprehension.
- Duplicate local open-position rows are surfaced as a reconciliation mismatch rather than silently overwritten.
- Reconciliation is scoped by configured trading mode and underlying.
- Unresolved active local orders are no longer silently excluded solely because their local trading date is old.
- Any mismatch remains fail-closed for entries.

**Important limitation:** the engine still adopts only one open position automatically. Multiple matched contracts remain locked for manual reconciliation. The current reconciliation is snapshot comparison, not a durable replay of every broker order/trade event. Full partial-exit fill allocation and restart replay are still incomplete.

### 5. Subscription lifecycle

- Failed `subscribe()` socket sends no longer leave tokens marked locally as subscribed.
- Failed `reconcile()` socket sends retain the prior desired set so the next attempt can retry.
- Live strike-pool updates stage and reconcile the desired subscription set before publishing the replacement selector.
- Existing pending/open contract identity is retained in the desired set.

### 6. Settings and strike-pool persistence

- Settings and strike-pool default averages are written in one SQL transaction before the new values are published in memory.
- A failed SQL write leaves the prior in-memory settings active.
- Live strike-pool update persists the candidate before applying it; if runtime application fails, it attempts to compensate by persisting the previous configuration. If compensation also fails, the engine receives a persistent manual entry lock.
- Legacy JSON export is best-effort only; SQL remains authoritative.
- Settings validation now checks the strike step against supported increments and validates the existing pool against the proposed increment.
- Settings version history deactivates the previous version and records the configured trading mode.
- New order and position rows now record the selected PAPER/LIVE mode; broker name/exchange are recorded on orders, and contract identity fields are stored on positions. This is required for mode-scoped reconciliation to match the correct local records.

**Important limitation:** version numbering still assumes a single writer. Concurrent settings requests across multiple processes require a database-level serialization/locking strategy.

### 7. Dashboard product behaviour

- Orders/positions screen refreshes orders and positions every three seconds and displays the active position, including entry, LTP, SL, target and unrealized P&L.
- Reports refresh periodically instead of remaining fixed at initial mount.
- API refresh failures are surfaced instead of silently leaving potentially stale values without warning.

## Validation performed

| Check | Result |
|---|---|
| Python AST parse | Passed for all backend Python files in this candidate |
| Focused unit tests | 55 passed |
| Angel One market-stream packet tests | Passed, including new failed-subscription retry tests |
| Authentication/session helper tests | Passed, including no loopback bypass, CSRF and expiry checks |
| Frontend TypeScript/TSX syntax transpilation | Passed for 13 source files |
| Full pytest suite | Blocked at collection because `pyotp` is unavailable in this environment; `aiosqlite` and `pyarrow` are also unavailable |
| Full frontend TypeScript build | Blocked because `vite/client` and `@types/node` dependencies are unavailable |
| Docker image build | Not run |
| Render deployment/health checks | Not run |
| Angel One authenticated session | Not tested |
| Live WebSocket feed against broker | Not tested |
| Broker order placement/modify/cancel | Not tested |
| Restart with real open broker position | Not tested |
| Exchange-side stop-loss behaviour | Not tested |

## Remaining production blockers

1. **Broker event ledger:** persist and replay broker order/trade updates using broker event IDs and transactional idempotency across process crashes. Angel One provides order-update mechanisms/postbacks; this application does not yet demonstrate a fully durable event-ingestion/replay pipeline.
2. **Partial exits:** allocate each exit fill against open quantity, calculate realized P&L and charges per fill, and recover residual quantity exactly after restart.
3. **Order ambiguity:** reconcile an order accepted immediately before process death without blindly resubmitting; test every submit/cancel/modify timeout boundary.
4. **Protective SL failure policy:** define and test an explicit emergency response if exchange-side SL placement fails. Software monitoring is not equivalent to exchange-side protection.
5. **Exit execution policy:** implement bounded price retries, price-band/slippage controls, circuit-limit handling and broker-confirmed terminal-state logic.
6. **Multi-contract recovery:** either implement deterministic adoption of every matched open contract or continue to fail closed and provide a clear manual-reconciliation workflow.
7. **Database migrations:** replace ad-hoc SQLite column additions with versioned migrations and test upgrades from every released schema. Run crash/interruption tests.
8. **Concurrency/singleton:** enforce one engine owner with a durable process/lease lock. SQLite + Render disk is a single-instance topology; use managed PostgreSQL plus leader election/worker separation before scaling.
9. **Security:** persist session revocation and rate limits; use per-user identities/roles and MFA for production operations. Review reverse-proxy trust and security headers.
10. **Broker-specific validation:** verify Angel One SmartAPI current request limits, static-IP/account requirements, websocket packet contract, postback signatures, order status mappings and exchange restrictions using a broker-approved test environment.
11. **Operational safety:** add alerts for readiness degradation, stale feed, reconciliation mismatch, unprotected position, DB failures and kill-switch completion.
12. **End-to-end drills:** execute PAPER and broker sandbox test matrices including network partitions, API throttling, process kill during each order lifecycle transition, database outage and reconnect storms.

## Deployment guidance

- Keep the backend engine and API together as one continuously running Render service for the current single-instance design.
- The current Render disk topology cannot be horizontally scaled; the mounted disk is single-instance and prevents zero-downtime deploys.
- Do not move the continuous engine into Vercel Functions. A separately hosted React static frontend is possible only after cross-site cookie/session policy is designed; the bundled same-origin dashboard is the safer current route.
- Use `/api/health/ready` as the Render health check. It is distinct from `/api/health/live`.
- PAPER mode only until all blockers and external broker approval requirements are closed.

## Release decision

**Do not enable LIVE mode.** This patch set improves the candidate's operational safety and dashboard access, but the unavailable integration dependencies and untested broker lifecycle mean that no claim of real-time production correctness or real-money safety is justified.
