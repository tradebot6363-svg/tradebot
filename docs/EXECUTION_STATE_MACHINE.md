# Execution and recovery invariants

## Order submission
- Commit a local order intent before contacting the broker.
- A transport exception after submission is UNKNOWN, never a rejection.
- UNKNOWN orders are not automatically resubmitted. Reconcile using broker order/trade books.
- Retry only after broker-confirmed terminal REJECTED/CANCELLED status and a new intent key.

## Fills
- Broker filled quantity is cumulative.
- Each sync stores only the positive delta since the last persisted cumulative quantity.
- Partial entry: cancel the remainder, confirm terminal state, then manage the actual filled quantity.
- Partial exit: cancel/confirm the remainder, query broker net position, update residual quantity and restore protection. If any state is uncertain, lock the position.

## Protective stop
- Never place a replacement stop while the previous stop can still execute.
- A cancel acknowledgement alone is insufficient; confirm CANCELLED/REJECTED via order status.
- If the stop is COMPLETE during a cancellation race, treat it as the exit and do not submit another sell.

## Square-off
- Use a LIMIT order from a fresh bid, rounded to the instrument tick.
- Never submit a second exit while a previous exit is unresolved.
- A residual position is not flat. Reconcile broker net quantity and keep protection active.
- A stale/missing quote or failed broker position query blocks blind exit submission and raises a critical incident.

## Startup
- Compare every relevant broker net position with every local OPEN position.
- Any mismatch or broker API failure blocks entries; never infer flatness from an exception.

## Active PAPER strategy
The paired selector uses the fixed window reference and deadband for direction. The candidate must have `Open < Average`, an observed crossing from below to `LTP >= Average`, and `LTP > Open`. The matching opposite contract must have `LTP < Open` and `LTP < Average`; its Open/Average ordering does not determine eligibility. Both legs require fresh distinct observations and the configured confirmation count, and conditions are revalidated before dispatch. Matching strike, expiry and explicit shared average are required. Legacy spot-level and overshoot gates do not apply to this selector. Paired behavior is PAPER-only while client decisions remain open.

## Live trigger-window changes
Trigger-window edits are serialized with engine steps and saved before they become active. A changed
window can affect the current IST session while the entry cutoff has not passed and no trade has
occurred. A flat session that closed without an entry can resume when its window is extended; if the
reference was not captured yet, the engine still requires a valid window-opening quote and never
substitutes a later price. Updates are rejected without persistence while an order, tracked position,
or untracked position is active. The one-entry token applies to the configured window; the daily cap
is a separate guard. Existing kill, feed, reconciliation, and entry locks are not bypassed.

## Restart recovery and broker reconciliation (fail-closed)

On every process/day start, including starts after the entry window, the engine authenticates and fetches both the broker net positions and the complete broker order book before allowing entries. The broker adapters must return an explicit successful empty list when the account is flat; transport/API failures raise and are treated as UNKNOWN, never as flat.

Reconciliation keys positions by `(exchange, tradingsymbol)` and compares signed net quantity. It also matches active local order rows to broker order IDs, detects broker-side active orders with no SQL row, local active orders missing at the broker, local submissions with no broker ID (ambiguous placement), and multiple active trigger-based SELL orders protecting one symbol. Any mismatch sets the entry lock and requires operator intervention.

A single exactly matching SQL/broker open position is adopted using its persisted entry price, quantity, stop, target and high-water mark. The instrument is re-resolved from the current broker instrument master by exact symbol. The existing protective order is linked by broker order ID. If no active protective order exists at the broker and no unresolved SQL SL submission exists, a replacement SL may be submitted. If the order book is unavailable, an active unlinked order exists, multiple protective orders exist, or the placement result is ambiguous, replacement is suppressed and the entry lock remains set. This avoids a duplicate sell-side stop order.

The broker order book is queried again immediately before SL restoration. The order manager also checks SQL for unresolved SL attempts before creating a new one. UNKNOWN is treated as active/ambiguous, not terminal. Never clear the lock merely because the API restarted.

Operational limitation: the in-memory paper broker does not survive a process restart. If a PAPER position exists only in its memory and not in the broker adapter after restart, reconciliation correctly reports a mismatch and blocks further trading; it cannot honestly reconstruct a lost simulated broker position. A persistent paper-broker ledger is required for seamless PAPER restart simulation. LIVE mode remains blocked pending broker-specific integration and operational validation.
