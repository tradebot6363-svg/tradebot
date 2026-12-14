"""Provisional paired premium strategy. The engine permits this selector in PAPER only."""
from dataclasses import dataclass
from datetime import datetime

from src.core.bias import BiasDirection
from src.core.conditions import InstrumentSide
from src.core.multi_strike import MultiStrikeSelector
from src.core.race_arbiter import ExecutionSignal


@dataclass
class Leg:
    below: bool = False
    count: int = 0
    timestamp: datetime | None = None


class PairedSelector(MultiStrikeSelector):
    def start_session(self, spot_open, instruments=None, today=None):
        slots = super().start_session(spot_open, instruments, today)
        missing = [f"{s.strike}{s.side.value}" for s in slots if s.enabled and not s.resolved]
        if missing:
            raise ValueError("Missing required paired contracts: " + ", ".join(missing))
        self.pairs = {}
        for slot in slots:
            if slot.enabled:
                self.pairs.setdefault(slot.offset_points, {})[slot.side] = slot
        if instruments is not None:
            exchanges = {inst.exchange for inst in instruments if inst.tradingsymbol in self._by_symbol}
            if len(exchanges) != 1:
                raise ValueError("Required paired contracts must resolve on a single exchange")
        self.epoch_start = None
        self.last_seen = {}
        self.opens = {}
        self.legs = {}
        self.rows = {}
        self.decision_reason = "Waiting for market observations"
        self.last_logged_decision = None
        self.expiry = self._nearest_expiry(instruments, today, self.underlying) if instruments else None
        return slots

    def on_window_replaced(self):
        super().on_window_replaced()
        self.legs.clear()
        self.rows.clear()

    def configured_average(self, symbol):
        return self._by_symbol[symbol].average

    def validate_claim(self, signal, spot, quotes, now, timeout):
        """Recheck a claimed setup without counting another observation."""
        if self.winner_symbol != signal.symbol or not self.arbiter.winner == signal:
            return False, "Signal is no longer the current winner"
        slot = self._by_symbol.get(signal.symbol)
        if slot is None:
            return False, "Candidate is no longer configured"
        other_side = InstrumentSide.PE if slot.side == InstrumentSide.CE else InstrumentSide.CE
        other = self.pairs[slot.offset_points][other_side]
        limit = min(timeout, float(self.config.opposite_confirmation_max_age_seconds))
        for name, quote, max_age in (("spot", spot, timeout), (slot.symbol, quotes.get(slot.symbol), limit),
                                     (other.symbol, quotes.get(other.symbol), limit)):
            if not quote or not quote.observed_at or quote.ltp <= 0:
                return False, f"Missing timestamped quote: {name}"
            age = (now - quote.observed_at).total_seconds()
            if age < 0 or age > max_age or (self.epoch_start and quote.observed_at < self.epoch_start):
                return False, f"Quote outside freshness window: {name}"
            if name != "spot":
                previous = self.last_seen.get(name)
                if previous and (quote.observed_at < previous[0] or
                                 (quote.observed_at == previous[0] and quote.ltp != previous[1])):
                    return False, f"Inconsistent quote timestamp: {name}"
        direction = self.direction(spot.ltp)
        expected = BiasDirection.BULLISH if slot.side == InstrumentSide.CE else BiasDirection.BEARISH
        if direction != expected:
            return False, "Market direction changed"
        candidate, opposite = quotes[slot.symbol], quotes[other.symbol]
        candidate_open, opposite_open = self.opens[slot.symbol], self.opens[other.symbol]
        primary, confirmation = self.legs.get(slot.symbol), self.legs.get(other.symbol)
        if not primary or not confirmation or not primary.below:
            return False, "Crossing history unavailable"
        if min(primary.count, confirmation.count) < self.config.confirm_ticks:
            return False, "Confirmation incomplete"
        if any(leg.timestamp is None or (now - leg.timestamp).total_seconds() < 0 or
               (now - leg.timestamp).total_seconds() > limit for leg in (primary, confirmation)):
            return False, "Confirmation expired"
        if not (candidate_open < slot.average and candidate.ltp > candidate_open and candidate.ltp >= slot.average):
            return False, "Candidate premium condition changed"
        if not (opposite.ltp < opposite_open and opposite.ltp < other.average):
            return False, "Opposite premium condition changed"
        return True, ""

    def on_spot_tick(self, spot):
        self.spot_ltp = spot
        bias = self.direction()
        if bias != self._last_bias:
            self.legs.clear()
            self.rows.clear()
            self._last_bias = bias
        return bias

    def evaluate_batch(self, spot, quotes, now, timeout):
        def fresh(q, limit):
            return (q and q.observed_at and q.ltp > 0
                    and (self.epoch_start is None or q.observed_at >= self.epoch_start)
                    and 0 <= (now - q.observed_at).total_seconds() <= limit)

        age_limit = min(timeout, float(self.config.opposite_confirmation_max_age_seconds))
        missing = [s for s in self._by_symbol if not fresh(quotes.get(s), age_limit)]
        if not fresh(spot, timeout):
            missing.insert(0, "spot")
        if missing:
            self.legs.clear()
            self.rows.clear()
            self._status.update(dict.fromkeys(self._by_symbol, "Waiting for fresh quotes: " + ", ".join(missing)))
            self.decision_reason = "Waiting for fresh quotes: " + ", ".join(missing)
            return
        for symbol in self._by_symbol:
            q = quotes[symbol]
            prior = self.last_seen.get(symbol)
            if prior and (q.observed_at < prior[0] or (q.observed_at == prior[0] and q.ltp != prior[1])):
                self.legs.clear()
                self.rows.clear()
                self._status.update(dict.fromkeys(self._by_symbol, "Inconsistent broker timestamp"))
                self.decision_reason = f"Inconsistent broker timestamp: {symbol}"
                return
        new_symbols = {s for s in self._by_symbol if self.last_seen.get(s) != (quotes[s].observed_at, quotes[s].ltp)}
        self.last_seen.update({s: (quotes[s].observed_at, quotes[s].ltp) for s in new_symbols})
        bias = self.on_spot_tick(spot.ltp)
        for symbol in self._by_symbol:
            q = quotes[symbol]
            if q.open and q.open > 0:
                self.opens.setdefault(symbol, q.open)
        if len(self.opens) != len(self._by_symbol) or bias == BiasDirection.NEUTRAL:
            self.legs.clear()
            self.rows.clear()
            self._status.update(dict.fromkeys(self._by_symbol, "Waiting for direction or official opens"))
            self.decision_reason = "Waiting for direction or official opens"
            return
        if not self.arbiter.is_within_window(now.strftime("%H:%M:%S")) or not self.guard.can_enter(now).allowed:
            return
        side = InstrumentSide.CE if bias == BiasDirection.BULLISH else InstrumentSide.PE
        required = self.config.confirm_ticks
        decisions = []
        for offset in sorted(self.pairs, key=lambda n: (abs(n), -n)):
            pair = self.pairs[offset]
            candidate = pair[side]
            other = pair[InstrumentSide.PE if side == InstrumentSide.CE else InstrumentSide.CE]
            for slot in (candidate, other):
                sym = slot.symbol
                q = quotes[sym]
                op, avg = self.opens[sym], slot.average
                leg = self.legs.setdefault(sym, Leg())
                if leg.timestamp and (q.observed_at < leg.timestamp or (q.observed_at-leg.timestamp).total_seconds() > age_limit):
                    leg = self.legs[sym] = Leg()
                new = sym in new_symbols
                if slot is candidate:
                    first, second = op < avg, q.ltp > op and q.ltp >= avg
                    if q.ltp < avg and new:
                        leg.below = True
                    valid = first and second and leg.below
                    status = ("Opening premium at or above average" if not first else
                              "Waiting for average crossing" if not valid else "Confirming candidate")
                else:
                    first, second = q.ltp < op, q.ltp < avg
                    valid = first and second
                    status = "Opposite confirms" if valid else "Waiting for opposite below open and average"
                if not valid:
                    leg.count = 0
                elif new:
                    leg.count = min(required, leg.count + 1)
                leg.timestamp = q.observed_at
                self.rows[sym] = dict(open=float(op), ltp=float(q.ltp), confirmations=leg.count,
                                      cond1_open_vs_avg=first, cond2_ltp_vs_avg=second,
                                      quote_fresh=True, observed_at=q.observed_at.isoformat(),
                                      candidate_above_open=(q.ltp > op) if slot is candidate else None,
                                      crossed_average=leg.below and q.ltp >= avg if slot is candidate else None)
                self._status[sym] = status
            for slot, mate in ((candidate, other), (other, candidate)):
                self.rows[slot.symbol].update(dual_confirmations=self.legs[mate.symbol].count,
                                              dual_confirmed=self.legs[mate.symbol].count >= required)
            decisions.append(f"{candidate.symbol}: {self._status[candidate.symbol]} "
                             f"{self.legs[candidate.symbol].count}/{required}; "
                             f"{other.symbol}: {self._status[other.symbol]} {self.legs[other.symbol].count}/{required}")
            if min(self.legs[candidate.symbol].count, self.legs[other.symbol].count) < required:
                continue
            reason = (f"paired_v1 window={self.arbiter.window_start}-{self.arbiter.window_end} R={self.window_reference} "
                      f"spot={spot.ltp}@{spot.observed_at.isoformat()} direction={bias.value} "
                      f"strike={candidate.strike} expiry={self.expiry} offset={offset} priority=ATM-then-nearest-upper "
                      f"average={candidate.average} crossing=observed freshness_limit={age_limit}s "
                      + " ".join(f"{s.symbol} open={self.opens[s.symbol]} ltp={quotes[s.symbol].ltp}@{quotes[s.symbol].observed_at.isoformat()} confirmations={self.legs[s.symbol].count}/{required}" for s in (candidate, other)))
            signal = ExecutionSignal(side, candidate.symbol, quotes[candidate.symbol].ltp, now.isoformat(), reason)
            if self.arbiter.claim_sync(signal):
                self.guard.on_entry_submitted()
                self.winner_symbol = candidate.symbol
                self._status[candidate.symbol] = "Signal selected"
                return signal
        self.decision_reason = " | ".join(decisions)

    def on_entry_rejected(self, symbol):
        super().on_entry_rejected(symbol)
        self.legs.clear()
        self.rows.clear()

    def snapshot(self):
        result = super().snapshot()
        result["strategy_version"] = "paired_v1"
        for row in result["ce"] + result["pe"]:
            row.update(trigger_level=None, level_eligible=False)
            row.update(self.rows.get(row["symbol"], {}))
        return result
