# TradeBot: Application Objective, Features, and Logic Analysis

## 1. What this application is

TradeBot is an NSE options-trading application for monitoring and executing a **rule-based, long-options strategy**. It combines:

- a React dashboard for configuration, monitoring, reporting, and emergency controls;
- a FastAPI backend and WebSocket telemetry service;
- a Python trading engine that runs a timed daily trading workflow;
- broker adapters for Angel One, Kite, and Kotak Neo; and
- a SQL database for orders, fills, positions, settings, audit logs, and recovery data.

Its normal operating mode is **PAPER** mode. In that mode, real broker market data is used, but buy/sell fills are simulated locally by the paper broker. The project explicitly describes live trading as gated: `LIVE` mode requires valid broker credentials, a deliberately configured confirmation phrase, and broker-specific checks. A passing test suite is not a guarantee that the strategy is suitable for real money.

The application’s primary objective is not to predict every market movement. It is to execute at most a tightly controlled, auditable options trade when a defined directional setup appears during a configured intraday window, while failing safely when data, broker state, or execution status is uncertain.

## 2. High-level architecture

```text
User / browser
    |
    | HTTPS/HTTP API + authenticated WebSocket
    v
React dashboard  <------------------------>  FastAPI API
                                                |
                                                v
                                          TradingEngine (about one cycle/second)
                                           |       |        |       |
                                           v       v        v       v
                                      Broker/feed  SQL DB  Notifications  Tick archive
                                           |
                                           v
                              Angel One / Kite / Kotak Neo, or paper broker
```

The `src.main` process starts the database, restores settings and the strike pool, obtains an engine-ownership lease, constructs the broker adapter, initializes the engine, and starts both the FastAPI server and the engine loop. The dashboard is served by the same application after its React bundle has been built.

Important ownership rule: only one engine instance may own a broker/mode/account combination. A database lease and fencing token are used to prevent two running processes from independently placing orders for the same account.

## 3. Daily trading lifecycle

The engine runs `step()` repeatedly (normally once per second). A finite-state machine prevents arbitrary jumps through the process.

```text
SYSTEM_INIT
  -> RECONCILING
  -> WAITING_FOR_INPUT
  -> INPUT_LOCKED
  -> PREPARING_SESSION
  -> CONNECTING_FEED
  -> WAITING_MARKET_OPEN
  -> CAPTURING_OPEN
  -> EVALUATING_TRIGGERS
  -> ORDER_SUBMITTED -> POSITION_ACTIVE -> POSITION_CLOSED
  -> MONITORING_EOD -> ARCHIVING_AND_BACKUP -> SYSTEM_IDLE

At any permitted point: EMERGENCY_STOP
```

The default schedule in `backend/config/default_config.yaml` is configurable:

| Phase | Default time (Asia/Kolkata) | Main logic |
|---|---:|---|
| Broker authentication | 09:00 | Authenticate, load instruments, reconcile previous state. |
| Market open | 09:15 | Record the official index open. Resolve contracts when the configured window opens. |
| Trigger window | 09:15–09:20 | Evaluate the configured strike pool and permit a new entry only in this window. |
| Auto square-off | 15:15 | Close any remaining position. |
| EOD backup | 15:45 | Archive ticks, log out of the broker, and end the session. |

Before allowing entries, the engine must prepare the session: authenticate to the broker, download the relevant instrument master, locate the underlying spot instrument, confirm quotes are available, and reconcile local database records against the broker’s positions and order book.

If today is a weekend or configured NSE holiday, the application remains idle. If it starts after the entry window, it does **not** open a new session trade; it still performs reconciliation so that an already-open or untracked broker position cannot be ignored.

## 4. Strategy objective and core decision logic

### 4.1 Market direction (bias)

At market open, the strategy records the broker-provided **official session open** of the underlying (for example, NIFTY). It does not fabricate this value from a later last-traded price.

For the opening window the official index open supplies the reference. A later window takes the first fresh timestamped underlying quote at or after its start, within the configured feed timeout (default three seconds). The database stores the reference and side-abort flags by date, exchange, underlying and window start. Restarting or extending an untraded window with the same start reuses that record. A later start with no saved reference and no opening observation blocks entries for that window.

Direction follows the current underlying price relative to the fixed reference.

| Condition | Bias | Candidate side |
|---|---|---|
| `spot LTP > window reference + deadband` | Bullish | CE (call option) only |
| `spot LTP < window reference - deadband` | Bearish | PE (put option) only |
| Otherwise | Neutral | No trade |

`direction_deadband_points` is configurable. It avoids calling a very small move bullish or bearish. With the default deadband of `0`, any positive move is bullish and any negative move is bearish.

When bias changes, opposite-side confirmation history is reset. This prevents confirmation collected under an earlier direction from being reused after the market reverses.

### 4.2 Strike pool construction

Rather than watching a single option, the application manages a configurable CE and PE pool:

- 1–20 slots may be configured per side;
- each slot has a point offset from the captured window reference;
- offsets are rounded to the configured strike step (NIFTY default: 50 points);
- each slot can use its own premium average or inherit its side’s default average;
- only enabled and successfully resolved contracts can participate.

For example, with a window reference of `25,000`, a CE slot offset of `+250` resolves to `25,250 CE`; a PE offset of `-100` resolves to `24,900 PE`. The engine selects the nearest valid expiry for the selected underlying, then matches each slot to an actual broker instrument by underlying, expiry, strike, and CE/PE type.

The engine uses the raw sum of reference and offset as the spot trigger. For example, a reference of 25,017 and a CE offset of +50 give a trigger of 25,067 and a rounded contract strike of 25,050 on a 50-point grid. CE eligibility requires spot at or above its trigger and bullish direction. PE eligibility requires spot at or below its trigger and bearish direction. Reversing through a trigger clears the candidate's streak.

Spot strictly above the highest enabled CE trigger aborts CE entries for the window. Spot strictly below the lowest enabled PE trigger aborts PE entries. The boundary itself remains eligible. Each side can still confirm the opposite side. The Decision Journal records the spot and breached boundary. A pool edit retains existing aborts and the fixed reference.

### 4.3 Per-option condition engine

Each resolved option receives an independent `ConditionEngine`. It captures that option’s official open and evaluates its live LTP against the configured premium average.

For the direction-aligned option, the primary conditions are:

```text
Condition 1: option open price > option average
Condition 2: current option LTP > option average
```

Both conditions must be true together for the configured number of **consecutive distinct ticks** (default: 2). Repeated identical LTP values are deliberately ignored, so a cached quote cannot falsely count as multiple confirmations. If either condition becomes false, the confirmation counter returns to zero.

The candidate is only the direction-aligned side:

| Current bias | Tradable candidate | Required primary setup |
|---|---|---|
| Bullish | CE | CE open > CE average and CE LTP > CE average |
| Bearish | PE | PE open > PE average and PE LTP > PE average |
| Neutral | None | No setup can trade |

### 4.4 Dual confirmation matrix

By default, `dual_confirmation` is required. This adds confirmation from at least one option on the opposite side, but the opposite-side option is **not bought**.

| Direction | Option that may be bought | Opposite-side confirmation |
|---|---|---|
| Bullish | CE | At least one PE has `open < PE average` and `LTP < PE average` for the configured consecutive ticks. |
| Bearish | PE | At least one CE has `open < CE average` and `LTP < CE average` for the configured consecutive ticks. |

The opposite confirmation must be recent: its age cannot exceed `opposite_confirmation_max_age_seconds` (default 3 seconds). This prevents a stale opposite-side observation from validating a later signal.

The implementation is long-only. `SELL` as an opposite action is explicitly rejected. A non-aligned option can provide confirmation, but it is never a direct sell signal and is normally not an execution candidate.

### 4.5 First-signal-wins rule

Several strikes can qualify close together. The `RaceArbiter` is a lock-protected single execution token:

1. A direction-aligned strike completes its own confirmation.
2. A recent opposite-side confirmation exists.
3. The entry guard says a trade is allowed.
4. The first signal atomically claims the token.
5. The token is sealed; all other strikes are locked out for that window.

This is important because the strategy evaluates a pool and quotes may arrive close together. It ensures that two simultaneous signals cannot create two accidental entries.

## 5. Entry controls and order logic

### 5.1 Entry guard

The entry guard blocks a new entry when any of these conditions applies:

- an earlier entry order is pending;
- an existing position is open;
- the current trigger window has already traded;
- an explicit daily trade cap has been reached;
- an optional post-exit cooldown has not elapsed; or
- the same setup has not first become invalid and re-armed.

An order submission consumes the window trade token immediately. A definite broker rejection refunds it; an unfilled order cancelled at the end of the window does not reopen the already-consumed window.

### 5.2 Pre-trade risk checks

Before an order is sent, the engine calculates quantity as:

```text
quantity = configured lots × instrument lot size
```

It then rejects the trade when any configured constraint fails:

| Check | Default limit |
|---|---:|
| Daily net loss already reached | INR 5,000 |
| Lots requested | Maximum 10 |
| Order value (`LTP × quantity`) | Maximum INR 200,000 |
| Bid–ask spread | Maximum 2 points |
| Market depth | Minimum 100 quantity, when depth is supplied |
| Time | Must still be inside the trigger window |

Unknown market-depth data alone does not reject the trade; a known depth below the minimum does. The engine also rechecks the time after database/risk work, because those operations could carry the process past the entry cutoff.

### 5.3 Order submission and fill handling

The execution manager records the local order intent before contacting the broker. This supports auditability and helps prevent duplicate submissions.

The default configured entry type is `LIMIT_BUFFER`: a limit buy is based on the triggering LTP plus the allowed buffer and rounded to the instrument tick size. The order manager has retry settings, but ambiguous network/submission results are not treated as safe rejections. They are marked `UNKNOWN`, new entries are locked, and broker reconciliation is required.

After submission, the engine polls order status:

- **Complete fill:** create and persist the position using the broker-confirmed average price and quantity.
- **Partial fill:** cancel the remainder, confirm terminal status, and manage only the actually filled quantity.
- **Rejected/cancelled with zero fill:** return to trigger evaluation only if the window is still open and the broker outcome is definite.
- **Still pending at window end:** cancel and confirm its state; do not make a new entry.
- **Unknown/inconsistent fill information:** lock trading and require reconciliation rather than guessing.

## 6. Position, stop-loss, target, and exit logic

Once an entry fills, the bot persists a position and tries to place a broker-side protective stop-loss order. The protection logic has two layers:

1. **Exchange/broker stop-loss:** a protective SELL stop-loss order is submitted when possible.
2. **Software risk monitoring:** the engine watches LTP and requests exits for target, stop, trailing-stop, window-end, daily-loss, and EOD conditions.

Default point-based values are:

| Rule | Default |
|---|---:|
| Initial stop loss | Entry price − 20 points |
| Target | Entry price + 40 points |
| Trailing starts after | +15 points profit |
| Trailing step | 5 points |

The trailing stop only moves upward; it never loosens. When a new ratchet is needed, the new value is saved and the broker stop is modified. In-memory confirmation is completed only after the broker/DB operation succeeds, so the displayed stop does not claim protection that the broker failed to accept.

Exit causes include:

- target reached;
- software stop-loss reached;
- exchange stop-loss filled;
- trailing-stop update followed by a stop breach;
- configured trigger-window end for the position;
- aggregate realised plus unrealised loss exceeding the daily loss limit;
- manual/emergency kill switch;
- manual square-off request; and
- automatic square-off at the configured EOD time.

The daily-loss check is portfolio-aware: it totals realised daily net P&L plus unrealised P&L across every managed open position. If breached, the engine pauses/kills new activity and attempts to close all managed positions.

For exits, the engine avoids submitting a second exit while a previous exit is unresolved. It handles partial exits by cancelling/confirming the remainder, reconciling broker net quantity, recording only actual fill deltas, and restoring protection on a residual position. Missing quotes, stale data, unknown broker responses, or uncertain quantities are treated as safety incidents rather than opportunities to blindly submit another order.

## 7. Data integrity, recovery, and fail-closed behaviour

The application is designed around the principle: **unknown is not flat, rejected, or safe**.

On start/restart, the reconciler compares broker and SQL data by `(exchange, trading symbol)`. It checks:

- open broker positions versus open database positions and their net quantities;
- active broker orders versus local order records;
- orphan broker orders with no local record;
- local active orders missing from the broker;
- ambiguous local submissions without a broker ID;
- symbol, exchange, side, quantity, and status mismatches; and
- duplicate protective stop orders for a live position.

Only an explicitly successful reconciliation allows normal trading. A mismatch, broker API failure, lost lease, unknown order submission, unknown fill, or untracked position creates an entry lock. Existing positions continue to be managed where safely possible, but the engine refuses new entries.

The system maintains persistent records for settings versions, strike-pool state, sessions, official open prices, condition evaluations, signals, orders, fills, positions, daily P&L, event logs, alerts, authentication sessions, leases, and exit allocations. SQL is authoritative for settings and strike-pool state; `backend/data/strike_pool.json` is retained as a recovery/export copy.

The engine also records tick data and archives it at end of day. Event-journal persistence is intentionally non-blocking: a logging failure should not stop risk management.

## 8. User-facing functionality

After authenticated login, the dashboard provides:

| Area | Functionality |
|---|---|
| Live Dashboard | Engine state, broker/mode status, spot/open/bias metrics, active positions, condition matrix, and recent decision journal. |
| Orders & Positions | Persisted order and position views, including fills, status, P&L, and exit reason. |
| Daily Parameters | Strategy/risk parameters, lots, stop/target, exchange/underlying, and trigger-window configuration. Validation protects unsafe edits. |
| Strike Pool | CE/PE offsets, averages, enabled flags, confirmation ticks, and direction deadband. Invalid pools cannot be saved. |
| Performance Reports | Closed-position summary, win rate, gross/net P&L, charges, profit factor, drawdown, CE/PE breakdown, equity curve, and CSV export. |
| Decision Journal | Chronological operational and strategy events for audit/debugging. |
| Broker tools | Broker status, test connection, and market-data status. |
| Controls | Pause, resume, emergency kill switch, kill-switch reset, and square-off. |

The frontend uses an authenticated cookie session plus CSRF tokens for state-changing API requests. The WebSocket supplies current telemetry; the UI visibly warns when telemetry is stale, so a user is not encouraged to rely on an old dashboard state.

## 9. Controls and their intended behaviour

- **Pause:** stops new entries. Existing positions continue to be monitored and protected.
- **Resume:** attempts to allow the engine to continue only when its safety conditions permit it.
- **Kill switch:** blocks new entries, cancels pending entry activity where possible, and attempts to flatten open positions. It writes an audit record.
- **Reset kill switch:** does not reopen trading for the same day; it leaves the bot flat for the day and allows the next session to resume.
- **Square-off:** asks the engine to close open positions using its protected exit workflow.

Trigger-window edits receive extra safeguards. They are validated against market-open/EOD bounds, serialized with engine cycles, rejected when an order or position is active, and cannot overlap/restart a previously traded window. A valid replacement can be applied during a flat current session only when it remains safely in the future; otherwise it becomes a next-session setting.

## 10. Paper mode versus live mode

In **PAPER** mode, the paper broker receives live quotes from the configured broker data source and simulates the order book:

- market orders fill at LTP adjusted by configured slippage;
- limit orders remain open until price crosses the limit;
- stop orders remain trigger-pending until their trigger is reached;
- it enforces long-only selling (it will not invent a short position);
- paper state is persisted so it can be audited and recovered through the application’s storage flow.

In **LIVE** mode, the selected broker adapter would send actual broker API requests. Startup rejects live operation unless credentials and required confirmations are supplied. Angel One has additional static-IP and retail-algo acknowledgement checks in the startup logic. These guardrails reduce accidental activation; they are not a claim of exchange/broker certification.

## 11. Important implementation observations

1. The strategy is a short, time-windowed directional long-option strategy, not a market-making, short-option, or all-day trend-following bot.
2. It requires both a tradable-side setup and an opposite-side confirmation. This is stricter than simply buying a CE because spot is up or buying a PE because spot is down.
3. Every option uses its official daily premium open for the premium comparison. The underlying uses the fixed window reference for direction and levels.
4. Each window allows one entry. The default permits further independent windows on the same day. An explicit positive `risk.max_trades_per_day` adds a daily cap.
5. The configured trigger-window end is also used as a position exit deadline in the current engine flow. Consequently, a position entered in the default 09:15–09:20 window is normally closed at/after 09:20 if still open; the later 15:15 square-off is a final safety backstop rather than the usual holding target for such a trade.
6. The engine deliberately fails closed. A temporary broker issue may prevent a trade, which is preferable to falsely assuming an order did not submit or a position does not exist.
7. Dashboard state is monitoring information, not the source of truth. Broker and SQL reconciliation are the authoritative protections during restarts and uncertainty.

## 12. End-to-end example

Assume the official NIFTY open is `25,000`, the opening window reference is `25,000`, the highest enabled CE offset is `+250`, the current spot is `25,250`, the deadband is `0`, and the trigger window is open.

1. Spot is above the window reference and has reached the +250 trigger, so the CE is eligible in the **bullish** direction.
2. A CE slot at `+250` resolves to the nearest-expiry `25,250 CE`; its own average is, for example, `100`.
3. The CE opened at `101` and later has distinct LTP ticks of `102`, then `103`. Both are above the average, so it earns two primary confirmations.
4. At least one PE has also opened below its average and remains below it for two recent ticks. That PE confirms the bearish behaviour of the opposite side but is not bought.
5. The CE is eligible only if the entry guard, risk limits, fresh data, reconciliation status, lease, and trigger-window time all pass.
6. If it is the first eligible signal, it wins the race token. The bot calculates order quantity from lots × lot size, records the intent, submits the buffered limit buy, and waits for broker-confirmed status.
7. On fill, the bot writes the position, submits a protective stop, calculates target/trailing state, updates the dashboard, and emits journal/notification events.
8. It exits on a stop, target, window end, daily-loss event, manual control, or EOD safeguard. It then records actual fills, charges, realised P&L, and the exit reason for reporting.

## 13. Source areas reviewed

The analysis above is based primarily on:

- `backend/src/engine/trading_engine.py` — daily orchestration, entry, position management, exits, controls;
- `backend/src/core/conditions.py`, `bias.py`, `multi_strike.py`, `entry_guard.py`, `race_arbiter.py`, `risk.py`, and `fsm.py` — the strategy and safety primitives;
- `backend/src/execution/order_manager.py` and `reconciler.py` — order durability and restart protection;
- `backend/src/brokers/` and `src/main.py` — broker/paper/live startup behaviour;
- `backend/src/api/routes/` — dashboard APIs and configuration controls;
- `frontend/src/` — dashboard navigation, login, telemetry, and views; and
- configuration and engineering documents under `backend/config/` and `docs/`.
