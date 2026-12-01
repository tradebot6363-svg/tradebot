# Merge and Validation Report

## Source selection
- Base: `Trade_analysis_fixed (1).zip` (retained the complete `TradingEngine`, `MultiStrikeSelector`, `EntryGuard`, broker adapters, API and test suite).
- Selective comparison: `Trade_analysis (2).zip`. Its newer UI/API/backend changes were not copied wholesale because several changed API contracts or removed safety-critical strategy modules. In particular, its `main.py` does not preserve the original `TradingEngine` startup path.
- The second archive's `ConditionMatrix` expects a different telemetry shape and includes placeholder/demo values; the base pool-driven matrix was retained. The second archive's ParametersView uses a development lock bypass query parameter, so it was not merged.

## Changes applied
1. `StrikePoolConfig.dual_confirmation` now defaults to `True`, matching the PDF's explicit “Dual Confirmation” decision matrix.
2. The strike API defaults new configurations and legacy saved configurations without this field to dual confirmation enabled.
3. Opposite-side confirmation is timestamped and expires after a configurable 3-second maximum age. A stale or future-dated confirmation cannot authorize an entry.
4. The saved `data/strike_pool.json` default enables dual confirmation.
5. Session open capture no longer silently substitutes current LTP when the broker's official `open` is absent or invalid; the engine waits for a verified open.
6. `MarketFeedManager` now records per-symbol receipt timestamps and exposes `is_symbol_healthy()` / `stale_symbols()` so one active symbol cannot mask another symbol's stale state. This utility is not yet wired to a broker streaming feed.
7. Added regression tests for required, fresh dual confirmation and expiry of stale confirmation.

## Specification ambiguity
The PDF is internally inconsistent. Page 1, section 2 says that when the market moves below the opening price, the Put side uses “Open Below and Average Below”. Page 2's decision matrix instead specifies downward movement as CE “Open Below & Average Below” and PE “Open Above & Average Above”. This build follows the explicit page 2 decision matrix, including the paired opposite-side confirmation. Confirm this interpretation before enabling live orders.

## Validation performed
- `python -m compileall -q src tests`: passed.
- Selected isolated unit tests: 41 passed.
- Full pytest collection could not complete in this environment because optional/runtime dependencies were missing: `pyotp`, `pyarrow`, and `aiosqlite`.
- No live broker login, market WebSocket session, exchange order, paper-market session, or end-to-end real-time test was performed.

## Not certified for live trading
This build is a code-level improvement, not a live-trading certification. The base engine still uses periodic REST quote polling (`poll_interval=1.0`) rather than an integrated broker WebSocket event loop. Broker-specific streaming, exchange timestamps/sequence validation, robust reconnect/resubscribe, per-instrument feed-health enforcement in the entry path, partial-fill lifecycle verification, and live order reconciliation require additional implementation and testing. Keep `TRADE_MODE=PAPER` until those checks pass.

## Secret handling
The uploaded `.env` file is intentionally excluded from the output archive. Use `.env.example` to create a fresh local `.env`, and rotate any credentials that were present in the uploaded archive.
