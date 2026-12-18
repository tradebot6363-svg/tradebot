# TradeBot: Current Application and Engine Logic

Reviewed against the workspace on 18 December 2026. This guide describes the current source, including uncommitted changes to `paired_strategy.py` and the Condition Matrix. A deployed server may run a different commit. It is a code guide, not evidence of a successful live-market test or profitability. Settings and broker-specific behavior must be checked in the running deployment.

## 1. Purpose and architecture

TradeBot monitors a configurable underlying and option contracts, evaluates a directional paired-premium setup, and can submit and manage a long option position when its conditions and safeguards pass. The revised paired selector is restricted to PAPER mode pending client decisions.

The React frontend displays status, configuration, positions, orders, reports and journal messages. FastAPI routes authenticate requests and expose controls and settings. `TradingEngine` coordinates the clock, market data, strategy, execution, risk and persistence. Broker adapters normalize instruments, quotes and orders; the SQL database stores configuration and operational state. `OrderManager` and the reconciler manage order and broker state.

Main source: `backend/src/engine/trading_engine.py`, `backend/src/core/paired_strategy.py`, `backend/src/execution/`, `backend/src/storage/`, `backend/src/api/`, `frontend/src/`.

## 2. Trading day and engine cycle

1. The engine initializes, checks the trading calendar, prepares the broker session and instrument master, and reconciles persisted and broker state. A failed or uncertain reconciliation blocks entries.
2. Each cycle handles existing pending orders and positions, obtains market quotes, checks the clock and, when appropriate, captures the window reference and evaluates entry signals.
3. Pausing stops new entries while existing positions continue to be managed. A kill switch attempts to cancel pending entries and close positions; it does not guarantee an immediate fill.
4. Window end seals entry for that window. Pending entries are cancelled and open positions are submitted for exit through the existing execution safeguards. A submitted exit is not proof of a fill.
5. Scheduled square-off and end-of-day processing are separate from the configured trigger window. Times are controlled by the application configuration and interpreted in IST.

Main source: `TradingEngine._step`, `_new_day`, `_prepare`, `_reconcile`, `_manage_pending_entry`, `_manage_position`, `_eod`; `backend/src/core/fsm.py`.

## 3. Window reference and direction

The configured trigger window includes its start and excludes its end: `[start, end)`. For a window beginning at market open, the engine uses the official session spot open. For a later window, it captures an appropriately timestamped spot observation near the window start within the configured freshness interval. If a usable opening observation is missed, the window is blocked rather than using an arbitrary later price. The window reference is persisted and restored, including when only the end time changes.

For reference `R`, spot `S`, and configured deadband `D`:

- `S > R + D`: bullish, CE is the candidate.
- `S < R - D`: bearish, PE is the candidate.
- Otherwise, including equality at the boundaries: neutral, no new entry.

The spot reference is distinct from each option contract's official daily opening premium. A direction change clears the paired confirmation and crossing state.

Main source: `TradingEngine._capture_open`, `_observe_spot`, `RaceArbiter.is_within_window`, `PairedSelector.on_spot_tick`.

## 4. Strike pairs and configuration

The paired pool uses enabled CE and PE slots with matching offsets, including offset zero for ATM. Each enabled pair needs the same explicit, finite positive average premium on both sides. Defaults saved for older configurations do not replace these explicit pair averages. Offset values are multiples of the configured strike step; they select contracts and are not separate spot-entry gates in this strategy.

The selector resolves contracts using the underlying, strike and nearest eligible expiry from instrument metadata. An unresolved contract blocks its own CE/PE pair. An exchange inconsistency across resolved contracts blocks the pool. No averages are manufactured when saved legacy settings are incompatible; correct the pool explicitly before entries are allowed.

The engine activates `paired_v1` automatically for the active paper pool. Legacy `MultiStrikeSelector` code remains in the repository, but its older spot-level, overshoot and premium matrix should not be mistaken for the active paired-paper rules. The revised strategy is not silently activated in LIVE mode.

Main source: `StrikePoolConfig.validate`, `MultiStrikeSelector.start_session`, `PairedSelector.start_session`, `TradingEngine._capture_open`, `backend/src/api/routes/strikes.py`.

## 5. Entry conditions

Each pair consists of the direction-aligned **candidate**, which may be bought, and the same-strike opposite option, which only confirms the entry. Both must satisfy their conditions at the same evaluation.

For the candidate:

1. Its official daily option `Open < Average` (equality is invalid).
2. A fresh candidate observation below Average was seen in the current setup; a later observation must reach or exceed Average. A first observation already above Average does not manufacture a crossing.
3. Current `LTP > Open` and `LTP >= Average`.
4. The configured number of qualifying, distinct fresh observations is reached.

For the matching opposite option: `LTP < its Open` **and** `LTP < its Average`, with the configured confirmation count. Its Open may be below, equal to, or above Average. No opposite option is sold as part of entry.

Example: with bullish direction, CE Open 100, CE Average 110 and CE LTP touching 110 after an observed below-average quote can qualify; matching PE Open 90, Average 110 and LTP 85 can confirm. This example still requires both confirmation counts, freshness, risk and execution checks.

When multiple pairs qualify in the same evaluation, the selector evaluates ATM first, then increasing distance from ATM, with the upper offset first at equal distance. An atomic arbiter claims at most one winner for the window. A signal selected by the strategy is not necessarily an order submitted or filled.

Main source: `PairedSelector.evaluate_batch`, `validate_claim`, `RaceArbiter.claim_sync`.

## 6. Freshness, crossings and resets

The paired selector checks timestamped, positive finite prices and uses the configured feed timeout and opposite-confirmation age. Duplicate observations of the same timestamp and price do not add confirmation counts; a price change with an unchanged timestamp or a timestamp that moves backwards is rejected as inconsistent. Genuinely distinct fresh timestamps can count even if prices do not change.

Missing or stale option quotes or invalid supplied option opens clear the affected pair's setup. Missing or stale spot data and direction changes clear all paired setups. Material pool/window changes and rejected entries also clear relevant setup state. Falling below Average resets candidate confirmations and can arm a later upward crossing. Pair quote timestamp skew must be within the same applicable freshness limit at evaluation and final revalidation.

The option daily open is captured from the broker quote and retained for the session; it is not replaced by a later LTP. The window spot reference and crossing state have different purposes and lifecycles.

Main source: `PairedSelector.evaluate_batch`, `on_window_replaced`, `on_entry_rejected`, `TradingEngine._poll`.

## 7. One-window guard and entry dispatch

`EntryGuard` blocks entries while an entry is pending or a position is open, after the current window has consumed its entry, at an explicitly configured daily cap, and during any configured cooldown. A definite rejection can release the unfilled claim; a cancelled or expired unfilled entry at window end leaves that window consumed. A later eligible window can have a new slot, subject to all other guards. State is seeded from persistence and reconciliation after restart.

After a signal wins, the engine checks risk and re-fetches quotes. It revalidates direction, premium conditions, crossing/confirmations, freshness, claim, engine state, lease and window. A durable order intent is recorded before broker submission, then a final pre-dispatch validation is performed. A signal invalidated before submission is rejected/reset through the existing order state flow. An ambiguous broker submission is UNKNOWN and must be reconciled; it is not treated as a definite rejection or blindly retried.

Main source: `EntryGuard`, `RaceArbiter`, `TradingEngine._enter`, `backend/src/execution/order_manager.py`.

## 8. Risk, orders and positions

Pre-trade checks include the configured maximum daily loss, maximum lots and order value, and bid/ask spread and market depth when those data are available. Missing depth alone is not rejected by `check_pre_trade`. The engine also enforces its window, reconciliation, ownership, pause, kill and entry locks.

For a long position at entry `E`, stop-loss points `SL` and target points `T`, initial software levels are `E - SL` and `E + T`. When trailing is enabled, a new high reaching the configured activation amount can increase the software stop in configured steps; it never ratchets downward. Exchange protection must be reconciled, and exchange stop updates can fail or remain uncertain. `risk.py` checks target and stop before calculating a further ratchet.

Order handling preserves durable intents, broker status and fill accounting. Partial entries and exits require tracking actual filled/residual quantity, cancellation confirmation and protection of any remaining position. An unresolved exit or protective order must not result in an uncontrolled duplicate order. Stop, target, window-end, scheduled square-off and operator actions can initiate exit attempts; actual execution depends on order status and available market data.

Main source: `backend/src/core/risk.py`, `backend/src/execution/order_manager.py`, `TradingEngine._manage_pending_entry`, `_open_position`, `_manage_position`, `_ratchet`, `_exit`, `_restore_sl`.

## 9. Restart, persistence and ownership

Database records include settings versions, pool configuration, window state, signals, order intents and broker identifiers, fills, positions, events and ownership leases. On startup the engine reconciles broker positions and orders with local state; mismatches, unresolved submissions or broker-query failure can lock entries. Lease validation and fencing protect against more than one engine assuming ownership.

Paper execution state in an in-memory broker may not survive restart. A paper position that cannot be reconciled must not be assumed closed. SQLite is intended for local/single-process usage; database setup and migration details are in `DATABASE_AND_PERSISTENCE.md`. Never treat database or broker errors as evidence of a flat account.

Main source: `backend/src/storage/models.py`, `repository.py`, `safety.py`, `backend/src/execution/reconciler.py`, `TradingEngine._reconcile`.

## 10. Settings, UI and journal

Daily settings and paired pool updates pass backend validation and are synchronized with engine updates. Active or unresolved orders, positions and safety locks can prevent edits. A persistence/application failure must not silently leave a new configuration active. Keep CE and PE offsets and explicit averages matching when updating a pool.

The dashboard shows spot, direction, positions, pool rows and condition counts. For paired rows, Condition 1 and Condition 2 have different meanings for candidate and confirmation legs; the on-screen explanation states those meanings. Quote timestamps represent the available observation timestamp, displayed in IST. Status and winner information should be read together with actual order and position status.

The engine health indicator reports `READY` when every enabled pair has usable current data, `PARTIAL` when at least one pair has usable data and another does not, `WAITING` when no pair is currently ready or the window/reference is pending, and `LOCKED` for global safety or execution locks. Reasons identify unavailable pair offsets or the global lock. The raw `feed_healthy` field still describes all subscribed symbols and can be false when pair-level readiness is partial. Readiness describes data and safety state, not a guaranteed entry signal or order fill.

The decision journal records events and reasons such as waiting for a crossing, stale/inconsistent quotes, invalid pools, signal revalidation failure and window closure. Repeated state logging is limited; absence of an order must not be interpreted as a successful entry.

Main source: `backend/src/api/routes/settings.py`, `strikes.py`, `monitor.py`, `frontend/src/components/ConditionMatrix.tsx`, `DecisionJournal.tsx`, `OrdersView.tsx`, `ReportsView.tsx`.

## 11. Operational boundaries and client decisions

- This is a PAPER-only implementation for the revised strategy. Do not enable it for live orders until outstanding client decisions and release gates are approved.
- Same-strike/expiry pairing, observed crossing, use of official daily option opens, a fixed window spot reference, and priority among qualifying pairs are implementation interpretations documented for paper validation.
- The user supplies explicit pair averages; the engine does not calculate them from market prices or guarantee an entry or profit.
- A synthetic test is not evidence that a real broker feed supplies correct timestamps, instruments, opens or execution behavior. Actual broker-feed paper validation is still required.
- Other older documents may describe the historical legacy strategy. Refer to source and the current execution guide when interpreting conflicts.
