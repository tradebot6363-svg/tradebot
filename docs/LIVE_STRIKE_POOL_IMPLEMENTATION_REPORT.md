# Live CE/PE Strike Pool Implementation Report

## Implemented
- Strike-pool edits are accepted during an active session.
- The engine applies edits under its async step lock to avoid racing a strategy iteration.
- Live resolution uses the captured official market-open baseline, configured strike step,
  current underlying, nearest matching expiry and current instrument master.
- A replacement selector is constructed before swapping active state.
- New-pool confirmation counters restart; old pre-edit confirmations cannot carry over.
- The day's shared EntryGuard and already-awarded winner token are preserved.
- Pending/open trade instruments remain in the market-data polling set even if removed from
  the editable pool, so the existing trade continues to be managed against its original contract.
- Angel One subscriptions reconcile by exchange/token: stale subscriptions are removed,
  their cached ticks are discarded, shared tokens remain, and new tokens are subscribed.
- PAPER adapter delegates subscription reconciliation to its live data source.
- Dashboard strike editor no longer disables edits after session start and submits an
  explicitly labelled immediate-apply action.

## Verification performed
- Python compileall for backend source and tests: passed.
- Focused tests: 33 passed, covering multi-strike selection, Angel One market-stream behaviour,
  FSM, risk, entry guard and condition evaluation.
- Added a market-stream reconciliation test for stale-token removal and shared/new token retention.

## Not verified in this environment
- React production build: frontend dependencies are not installed in this environment.
- Engine end-to-end test collection: blocked because `pyarrow` is not installed here.
- Live Angel One WebSocket subscribe/unsubscribe acknowledgement and broker session behaviour.
- Real-time market session, actual option contract resolution, or broker order execution.

## Operational safety
Keep `TRADE_MODE=PAPER`. A live strike edit changes the candidate pool; it does not migrate
an existing pending/open position, cancel its protective orders, or place an order. Check the
resolved symbols and feed freshness in the dashboard after each edit. Do not enable LIVE trading
based on this code-level test alone.
