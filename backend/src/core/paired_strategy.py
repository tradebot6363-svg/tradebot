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
        self.expiry = self._nearest_expiry(instruments, today, self.underlying) if instruments else None
        return slots

    def on_window_replaced(self):
        super().on_window_replaced()
        self.legs.clear()
        self.rows.clear()

    def configured_average(self, symbol):
        return self._by_symbol[symbol].average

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
        if not fresh(spot, timeout) or any(not fresh(quotes.get(s), age_limit) for s in self._by_symbol):
            self.legs.clear()
            self.rows.clear()
            self._status.update(dict.fromkeys(self._by_symbol, "Waiting for fresh timestamped quotes"))
            return
        for symbol in self._by_symbol:
            q = quotes[symbol]
            prior = self.last_seen.get(symbol)
            if prior and (q.observed_at < prior[0] or (q.observed_at == prior[0] and q.ltp != prior[1])):
                self.legs.clear()
                self.rows.clear()
                self._status.update(dict.fromkeys(self._by_symbol, "Inconsistent broker timestamp"))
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
            return
        if not self.arbiter.is_within_window(now.strftime("%H:%M:%S")) or not self.guard.can_enter(now).allowed:
            return
        side = InstrumentSide.CE if bias == BiasDirection.BULLISH else InstrumentSide.PE
        required = self.config.confirm_ticks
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
                                      cond1_open_vs_avg=first, cond2_ltp_vs_avg=second)
                self._status[sym] = status
            for slot, mate in ((candidate, other), (other, candidate)):
                self.rows[slot.symbol].update(dual_confirmations=self.legs[mate.symbol].count,
                                              dual_confirmed=self.legs[mate.symbol].count >= required)
            if min(self.legs[candidate.symbol].count, self.legs[other.symbol].count) < required:
                continue
            reason = (f"paired_v1 window={self.arbiter.window_start}-{self.arbiter.window_end} R={self.window_reference} "
                      f"spot={spot.ltp}@{spot.observed_at.isoformat()} strike={candidate.strike} expiry={self.expiry} "
                      f"A={candidate.average} observations={required} "
                      + " ".join(f"{s.symbol} open={self.opens[s.symbol]} ltp={quotes[s.symbol].ltp}@{quotes[s.symbol].observed_at.isoformat()}" for s in (candidate, other)))
            signal = ExecutionSignal(side, candidate.symbol, quotes[candidate.symbol].ltp, now.isoformat(), reason)
            if self.arbiter.claim_sync(signal):
                self.guard.on_entry_submitted()
                self.winner_symbol = candidate.symbol
                self._status[candidate.symbol] = "Signal selected"
                return signal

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
