# Dynamic CE/PE strike pool

The strike pool supports **1–20 slots per side**. The original three CE and
three PE slots remain the initial defaults, not a fixed count.

- Add/remove CE and PE slots independently before the session starts.
- Each slot stores its signed index-point offset from the captured underlying
  session open, optional premium average, and enabled flag.
- The preview open is display-only. The engine captures the actual session open
  and resolves contracts against the broker instrument master.
- Enabled offsets must be whole multiples of configured `strike_step`; duplicate
  enabled offsets on the same side are rejected.
- Dual confirmation requires at least one enabled CE and one enabled PE slot.
- The traded, direction-aligned leg requires `Open > Average` and `LTP > Average`.
- The opposite leg confirms only; it requires `Open < Average` and `LTP < Average`.
- Both legs require the configured number of consecutive qualifying ticks.
- A stale or missing opposite-leg quote invalidates that confirmation immediately.
- API and core selector accept 1–20 slots per side. Existing 3+3 saved JSON
  configurations remain compatible.
- Strike-pool edits remain locked once the trading session starts.

Increasing slot count increases instrument subscriptions and tick processing.
Validate broker subscription limits and stream capacity before configuring a
large pool. Never silently treat an unresolved enabled slot as a fully available
pool; unresolved contracts must be visible and trading must fail closed where
required by the configured confirmation rules.

## Live configuration updates (Option B)

The strike-pool API now accepts edits while a session is active. The engine applies the new
configuration while holding its step lock, using the already-captured official market-open
baseline and the current instrument master. It builds the replacement selector before swapping
state, resets confirmation counters for the newly configured pool, and preserves the day's
entry guard/winner token. Existing pending/open trade instruments are retained in the polling set
until their lifecycle completes, even if removed from the editable pool.

Angel One market-data subscriptions are reconciled against the engine's desired instrument set:
removed tokens are unsubscribed and their cached ticks discarded; shared tokens remain subscribed;
new tokens are subscribed once. PAPER mode delegates this reconciliation to its live data source.

A live edit does not move an existing position to a different strike and does not place an order.
Contract resolution failures are represented as unresolved slots and should be checked in the live
pool snapshot before trading. Condition confirmation counters restart for the updated pool so stale
pre-edit confirmations cannot trigger an entry.
