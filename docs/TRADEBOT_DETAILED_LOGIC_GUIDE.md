# TradeBot: Detailed Application and Strategy Logic Guide

> **Current strategy update:** The strategy descriptions and examples below are historical legacy behavior. The active revised strategy is `paired_v1` in PAPER mode. Bullish selects CE and bearish selects PE using spot against the fixed window reference and deadband. The candidate requires its official daily Open < its explicit shared Average, an observed fresh crossing from below to LTP ≥ Average, LTP > Open, and configured confirmations. The matching strike/expiry opposite leg must simultaneously have LTP < its own Open and LTP < its Average; its Open/Average ordering does not determine eligibility. Both legs need fresh distinct observations and confirmation. ATM is preferred among simultaneously eligible pairs. Paired offsets select contracts; legacy spot-level and overshoot gates do not apply. One entry is allowed per window, subject to separate daily risk limits and execution guards. Selection alone is not an order fill. Revised behavior remains PAPER-only pending client decisions; incompatible saved pools must be corrected explicitly. The rest of this guide predates this strategy.

This guide describes the behavior implemented in the repository as reviewed on 14 December 2026. It explains the code, not a promise that a trade will be profitable or that the deployed service is running the same revision. Configuration values below are repository defaults unless an example is explicitly identified as a screenshot setting. Persisted settings and environment variables can override defaults. All times are Asia/Kolkata (IST).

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
- the reference plus each offset is rounded to the configured strike step (NIFTY default: 50 points) to select a contract;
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

Both conditions must be true together for the configured number of confirmations (default: 2). For the direction-aligned candidate, the `ConditionEngine` skips a repeated identical LTP; a changed LTP is needed to increment its count. If either condition becomes false, its count resets. The opposite-side counter is implemented separately and currently increments on each qualifying evaluation, even if its LTP is unchanged. Therefore, its two confirmations are not necessarily two distinct market-price changes; see the implementation caveats below.

The candidate is only the direction-aligned side:

| Current bias | Tradable candidate | Required primary setup |
|---|---|---|
| Bullish | CE | CE open > CE average and CE LTP > CE average |
| Bearish | PE | PE open > PE average and PE LTP > PE average |
| Neutral | None | No setup can trade |

### 4.4 Dual confirmation matrix

The default active pool configuration requires `dual_confirmation`. This adds confirmation from at least one option on the opposite side, but the opposite-side option is **not bought**.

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

The software trailing stop only moves upward; it never loosens. `on_tick` advances the software stop first and proposes a broker-stop update. The engine saves the risk value, then tries to modify the protective order and confirms the broker stop when successful. If modification fails, it attempts a safe cancellation and replacement. The software stop can therefore be ahead of the confirmed broker stop; the displayed software level alone does not prove the broker accepted that protection.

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

For exits, the engine avoids submitting a second exit while a previous exit is unresolved. It handles partial exits by cancelling/confirming the remainder, reconciling broker net quantity, recording only actual fill deltas, and restoring protection on a residual position. Missing quotes, unknown broker responses, or uncertain quantities can prevent an exit. The exit path requires a positive bid and checks protective-order status, but its direct quote fetch does not independently verify `observed_at` freshness in the code reviewed; a positive bid alone does not prove freshness. An exit can remain pending or fail, and reconciliation may be needed.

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
4. At least one PE has also opened below its average and remains below it for two recent qualifying evaluations. That PE confirms the bearish behaviour of the opposite side but is not bought.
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


## 14. Read the dashboard using the actual example

The following values are taken from the screenshots in this conversation. They are examples, not universal defaults.

| Displayed item | Example | Meaning |
|---|---:|---|
| Window | 10:05-10:10 | Entries are considered from 10:05 inclusive until 10:10 exclusive; an open position is due for an exit at the end. |
| Window reference | 25,901 | Captured underlying reference for this window, not the option price and not necessarily the daily open. |
| Spot | 25,907 | Underlying index value. With zero deadband it is above 25,901, so bias is bullish. |
| CE slot offset | -50 | The raw CE trigger is 25,901 - 50 = 25,851; the selected contract strike is rounded to 25,850 for a 50-point step. |
| Entry and quantity | 140.10; 65 | Example simulated option entry and units. One lot is not universally 65; the instrument master provides lot size. |
| Stop and target | 115.10; 165.10 | Entry minus 25 and entry plus 25, as configured in that screenshot. |
| Exit | 145.20 at 10:10:01 | `WINDOW_END` exit. Gross `(145.20 - 140.10) * 65 = INR 331.50`; journal shows charges INR 69.42 and net INR 262.08. |

The row's **Spot level** is a threshold for the underlying. **Strike** is the option contract strike. **Open**, **LTP**, and **Avg** are option premiums. The comparison labels on the opposite-side rows represent below-average confirmation, while the candidate side uses above-average conditions. A green `Eligible` on a row is only a level check: direction, opens, quote availability, confirmations, race, risk, and order checks still matter.

## 15. Detailed timeline and edge cases

### 15.1 Preparation and opening reference

1. At startup, load persisted settings/pool and acquire the engine lease; reconcile broker order and position state. Preparation includes broker authentication, fetching the instrument master, and resolving the selected index spot instrument.
2. For the window starting at the configured market open, the engine uses the broker-provided official daily open. If unavailable, it waits; it does not substitute a later LTP for that official open.
3. For another start time, the engine needs a positive spot quote with a usable broker observation time at or after the start and within `stale_feed_timeout_seconds` of the start. The default is 3 seconds. The quote also passes the poll's freshness check relative to receipt.
4. If the reference was already persisted for the same date/exchange/underlying/start, it is restored. If no qualifying quote was captured by the deadline, `WINDOW_REFERENCE_MISSED` blocks the window. The current engine can accept an in-time observation processed just after the deadline if that quote is still fresh at receipt.
5. The Kotak adapter reads documented `lstup_time` and other supported fields; absent or unparseable timestamps remain unknown. It does not replace a missing exchange timestamp with the local receive time. Broker timestamps that are stale, future-dated, absent, or unsupported can still prevent capture.

### 15.2 Pool, levels, and aborts

The raw level is `window_reference + offset`. Strike rounding is half-up to the configured grid. The two are deliberately different: 25,901 + 50 = level 25,951, while the nearest 50-point strike is 25,950. At exactly the CE level, CE level eligibility passes; at exactly the PE level, PE level eligibility passes. Direction must also align.

Before an entry is consumed, spot strictly above the highest enabled CE level aborts CE for that window, and spot strictly below the lowest enabled PE level aborts PE. This is a window-side abort, not just an individual strike rejection. A reversal or pool edit does not erase a recorded abort; the other side can still confirm. A new valid window has its own reference and abort state.

An unresolved or duplicate rounded contract is not a candidate. Additionally, the active strategy evaluation waits for current quotes and official opens for **all enabled resolved slots**; an unavailable option can therefore prevent the entire pool from evaluating even when another option looks eligible. Disabling a strike is a configuration change and must be considered in terms of the intended strategy.

### 15.3 Confirmation and entry in order

1. Spot chooses bullish, bearish, or neutral relative to the fixed reference and deadband. Neutral means no candidate entry.
2. A candidate on the aligned side must have reached its level, must not be aborted, and must have official option open and LTP strictly above its own effective average. Equality does not pass.
3. The aligned option's `ConditionEngine` counts qualifying price changes up to the configured threshold. Duplicate equal LTP values do not increment that counter.
4. At least one opposite option must have open and LTP strictly below its own average and enough qualifying evaluations. Its confirmation must be recent (default maximum age 3 seconds). In the reviewed implementation the separate opposite counter can advance on repeated identical LTP evaluations; this is a real distinction from the aligned counter, not proof of new exchange ticks.
5. Bias changes clear confirmation history; missing quotes or falling back through a candidate's level clear relevant state. The selector checks the guard, claims the race token and passes the winner to the engine. The risk and broker checks can still reject or block it.
6. An explicitly rejected entry frees the token subject to re-arming. An ambiguous broker response does not prove rejection and locks further entries pending reconciliation.

### 15.4 Trailing-stop arithmetic example

Suppose entry = 140, initial stop distance = 25, target distance = 40, trailing activation = 15 and step = 5. Initial software stop = 115 and target = 180. At LTP 155, profit reaches 15 and the proposed software stop becomes 130. At LTP 160, it becomes 135. At LTP 162, it remains 135; at 165 it becomes 140. Price falling does not lower the stop. At or above the target the target exit is checked first; at or below the current software stop the stop exit is requested. Broker-order modification may fail or lag, so the software level is not confirmation of exchange protection.

### 15.5 Window end, cancellation, and exits

The allowed time is `[start, end)`: 10:05:00 is within a 10:05-10:10 window; 10:10:00 is outside it. At the end the engine cancels pending entries, confirms their broker status, and attempts to close open positions. If the stop already filled, it reconciles that fill. For a separate exit it requires a positive bid, checks and cancels the existing stop when safe, then places a marketable limit sell using a buffer. Partial fills and uncertain order states require reconciliation; the exit is not guaranteed to fill at the boundary or at a particular price. The earlier 10:10:01 screenshot is an observed paper fill, not a guaranteed latency.

### 15.6 Freshness and the observed `STALE_FEED` message

The poll filters nonpositive prices and quotes with supplied timestamps outside the freshness interval. For a later window, spot without a usable observation timestamp is removed. Some option quotes with no timestamp can still pass this particular poll filter, so the label "fresh" in other messages should not be interpreted as a verified exchange timestamp for every option.

The poll requests spot, resolved pool instruments, and pending/open position instruments. `stale_symbols` contains instruments missing from that poll after filtering. A single missing instrument makes that poll unhealthy. While a position is open, transition into an unhealthy poll generates `STALE_FEED`; recovery clears the alert flag, so an intermittent symbol can produce repeated warnings. The revised journal names missing symbols and a basic reason. It does not prove that every market quote is absent or identify whether the cause is exchange inactivity, broker response, timestamp age, or network behavior.

In PAPER mode, the paper broker simulates its stop and needs market-data processing; it is not a real exchange stop. In LIVE mode a submitted protective stop still needs broker-side status verification. Do not infer actual protection solely from the dashboard word `SUBMITTED`.

## 16. Implementation caveats and boundaries

- This is a description of source code, not a broker certification, production validation, trading recommendation, or guarantee of profit. The screenshots confirm one paper window captured and exited, not that every feed or live-order path is healthy.
- The default configuration is not necessarily the current database configuration. Strategy version, strike offsets, averages, window, stop, target, risk values, and broker mode should be checked on the running installation.
- The opposite-side confirmation counter currently counts qualifying evaluations, including unchanged option LTPs. The aligned condition engine deduplicates identical LTP. Do not assume both sides require distinct exchange ticks.
- With `observed_at=None`, option quotes are not universally rejected in the poll. For the later-window spot capture, an unknown timestamp is rejected. Quote timestamp quality depends on the broker adapter and upstream response.
- The paper broker caches last prices and attempts matching during order submission/modification as well as on market-data updates. A locally cached price is not an independently verified current exchange quote. Paper simulations do not prove live fill quality or live exchange stop behavior.
- An exit attempt checks a positive bid from a direct broker quote call; the reviewed exit path does not separately validate its timestamp. A broker-provided bid may be stale despite the log calling it fresh.
- A stop-limit order can trigger without filling. Submitted, acknowledged, filled, and reconciled are different states; the position can remain open after a requested exit or a triggered stop.
- The repository contains historical documents and legacy helper classes. The currently active multi-strike engine compares live spot with the window reference; legacy helpers, old comments, and the visible ATM rule are not sufficient evidence that the active pool follows a single-contract ATM rule.
- The application records estimated charges using configuration; actual fees, taxes, brokerage, rounding, and broker contract notes can differ. Partial-fill charges use allocation logic.
- `TRADING READY`, dashboard WebSocket connectivity, and an active broker session are different indicators. A connected UI WebSocket does not establish that every market-data instrument is current.
- End-of-window, kill-switch, manual square-off, and daily-loss actions request exits. They cannot guarantee immediate execution or eliminate gap, slippage, broker, and connectivity risk.

## 17. Code map for further review

| Question | Primary implementation |
|---|---|
| How does each engine cycle run and manage the window? | `backend/src/engine/trading_engine.py`: `_step`, `_poll`, `_capture_open`, `_enter`, `_manage_pending_entry`, `_manage_position`, `_exit`. |
| How are CE/PE slots, direction, triggers, aborts, confirmations and winner calculated? | `backend/src/core/multi_strike.py`, `conditions.py`, `race_arbiter.py`, and `entry_guard.py`. |
| How are instrument strikes rounded and contracts located? | `backend/src/data/strike_resolver.py` and `MultiStrikeSelector.start_session`. |
| What are limits and trailing-stop calculations? | `backend/src/core/risk.py` and `backend/config/default_config.yaml`. |
| How are orders submitted, cancelled, and synchronized? | `backend/src/execution/order_manager.py`; restart checks in `reconciler.py`. |
| How do live broker and paper execution differ? | `backend/src/brokers/kotakneo/adapter.py`, other broker adapters, and `backend/src/brokers/mock/paper_broker.py`. |
| Where are state, configuration, and journal records stored? | `backend/src/storage/models.py`, `repository.py`, `session.py`; routes under `backend/src/api/routes/`. |
| What creates the dashboard and its matrix? | `frontend/src/components/MetricCards.tsx`, `ConditionMatrix.tsx`, `ParametersView.tsx`, `StrikePoolPanel.tsx`, `DecisionJournal.tsx`, and `App.tsx`. |

For deeper forensic work, inspect these functions and the running version's database and logs together. Comments and historical docs can describe earlier behavior; executable code and observed broker responses take precedence.
