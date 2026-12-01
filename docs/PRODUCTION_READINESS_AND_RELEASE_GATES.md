# Production-readiness engineering report (Angel One)

## Status
This is a hardened **paper-trading candidate**, not a certified or approved live-trading product. LIVE mode is intentionally blocked in `src/main.py`. Do not remove that gate merely to force orders through.

## Changes in this build
1. Added an Angel One SmartAPI WebSocket V2 market-data client using TLS certificate verification, reconnect backoff, resubscription, QUOTE-mode decoding, application heartbeat and per-instrument freshness.
2. Angel One quote reads now use only fresh WebSocket snapshots. Missing/stale ticks are omitted; there is no silent REST quote fallback. The engine's feed watchdog can therefore block evaluation when data is absent.
3. Added `/api/broker/market-data-status` to report socket health without exposing credentials/tokens.
4. Added explicit static-IP registration and retail-algo undertaking settings to the local environment template.
5. Added hard LIVE-mode refusal until compliance and execution blockers are independently resolved.
6. Added deterministic WebSocket packet-decoding tests.
7. Preserved PAPER as the default and excluded local `.env` secrets.

## Strategy specification blocker
The implementation now follows the explicit page 2 decision matrix:
- Bullish CE: executed CE requires `Open > Average` and `LTP > Average`; PE below/below confirms only.
- Bearish PE: executed PE requires `Open > Average` and `LTP > Average`; CE below/below confirms only.
This is the matrix interpretation implemented in code and tests. The page 1 prose uses a conflicting below/below PE description, so the owner must explicitly approve this matrix selection before any live use.

## Remaining blockers before LIVE can be considered
- Verify Angel One account, API app, static IP mapping and applicable client classification/undertaking with Angel One.
- Obtain broker confirmation that this exact client-generated strategy and API usage is permitted under the current retail-algo process. A software flag is not proof of registration or eligibility.
- Confirm the correct instrument master, exchange type, token mapping, price scaling, market session open semantics and quote freshness against live broker packets.
- Implement and validate Angel One order-update WebSocket/postback ingestion; REST order-book polling alone is not sufficient for robust state reconciliation.
- Fix partial-fill accounting for both entries and exits, including incremental fill persistence and residual quantity.
- Resolve ambiguous order-submit timeouts without blind resubmission; reconcile by broker order book/trade book before retrying.
- Replace algorithmic market exits with a broker/exchange-permitted order policy. NSE FAQ says market and IOC orders are not permitted for algo orders; this code currently has market-order exit logic, so LIVE must remain blocked until this is redesigned and tested.
- Verify exchange-side SL placement, trigger behavior, cancel/replace races, rejected SL, and position flattening under network loss. A software stop is not a guaranteed stop.
- Implement restart recovery for open orders, partially filled orders, fills and positions; compare broker order book, trade book and net positions before enabling entries.
- Run multi-day paper trading with real market data, replay tests, fault injection, clock drift tests, network interruption tests and reconciliation reports.
- Obtain a controlled broker-approved validation / mock process where required. Do not use live capital as a test harness.
- Security review: rotate any credentials ever included in prior ZIPs; use a dedicated local `.env`, strong dashboard secrets, least privilege, secure backups and host firewall.
- Validate the frontend production build, API auth, kill switch and operational monitoring on the target Windows host.

## Regulatory notes (India; verify with broker/exchange before deployment)
- SEBI's retail-algo framework applies from 1 April 2026 (SEBI circular 2025/132).
- Angel One SmartAPI states that for new static-IP-based API keys, place/modify/cancel requests must originate from the registered static IP.
- NSE Circular NSE/INSP/77559 dated 20 November 2026 clarifies that the static-IP route is intended for tech-savvy retail investors who develop their own algos using programming knowledge, and requires a broker-obtained undertaking including acknowledgement of responsibility for losses caused by the algo logic.
- NSE FAQ states market and IOC orders are not allowed for algo orders. The exact product/account/API route and any thresholds/registration/tagging must be confirmed with Angel One.

## Validation performed in this environment
- Python AST parse: all source files parsed successfully.
- Full pytest collection could not be completed in this environment because required runtime dependencies are missing (including `pyotp`, `pyarrow`, and `aiosqlite`). Install project dependencies in the target venv and run the full suite.
- No Angel One credentials were provided; no broker login, live socket, real order, fill, exchange SL or paper session was exercised.
- No profitability or execution-quality claim is made.
