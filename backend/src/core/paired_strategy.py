"""Provisional paired premium strategy. The engine permits this selector in PAPER only."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from src.core.bias import BiasDirection
from src.core.conditions import InstrumentSide
from src.core.multi_strike import MultiStrikeSelector
from src.core.race_arbiter import ExecutionSignal


def _positive_finite(value):
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        return False
    try:
        number = Decimal(str(value))
        return number.is_finite() and number > 0
    except (InvalidOperation, TypeError, ValueError):
        return False


@dataclass
class Leg:
    below: bool = False
    count: int = 0
    timestamp: datetime | None = None


class PairedSelector(MultiStrikeSelector):
    def start_session(self, spot_open, instruments=None, today=None):
        slots = super().start_session(spot_open, instruments, today)
        self.pairs = {}
        for slot in slots:
            if slot.enabled:
                self.pairs.setdefault(slot.offset_points, {})[slot.side] = slot
        if not any(all(s.resolved and s.symbol for s in pair.values()) for pair in self.pairs.values()):
            raise ValueError("Missing required paired contracts: no complete CE/PE pair is available")
        if instruments is not None:
            exchanges = {inst.exchange for inst in instruments if inst.tradingsymbol in self._by_symbol}
            if len(exchanges) > 1:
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

    def pair_readiness(self, spot, quotes, now, timeout):
        """Report data readiness only; this does not claim or evaluate a signal."""
        limit = min(timeout, float(self.config.opposite_confirmation_max_age_seconds))

        def fresh(q, max_age):
            if (not q or not q.observed_at or not _positive_finite(q.ltp)
                    or (q.open is not None and not _positive_finite(q.open))):
                return False
            try:
                age = (now - q.observed_at).total_seconds()
                return 0 <= age <= max_age and (self.epoch_start is None or q.observed_at >= self.epoch_start)
            except (TypeError, ValueError, OverflowError):
                return False

        if not fresh(spot, timeout):
            return False, [], ["Spot quote is missing, invalid or stale"]
        ready, unavailable = [], []
        for offset, pair in sorted(self.pairs.items()):
            slots = list(pair.values())
            reason = None
            if len(slots) != 2 or any(not s.resolved or not s.symbol for s in slots):
                reason = "contract unresolved"
            elif any(not fresh(quotes.get(s.symbol), limit) for s in slots):
                reason = "quote missing, invalid or stale"
            else:
                observed = [quotes[s.symbol].observed_at for s in slots]
                if abs((observed[0] - observed[1]).total_seconds()) > limit:
                    reason = "quote timestamp skew exceeds limit"
                for s in slots:
                    q = quotes[s.symbol]
                    previous = self.last_seen.get(s.symbol)
                    if previous and q.observed_at < previous[0]:
                        reason = "inconsistent broker timestamp"
                    if s.symbol not in self.opens and q.open is None:
                        reason = "official open unavailable"
            if reason:
                unavailable.append(f"Offset {offset:+d}: {reason}")
            else:
                ready.append(offset)
        return True, ready, unavailable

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
            if (not quote or not quote.observed_at or not _positive_finite(quote.ltp)
                    or (quote.open is not None and not _positive_finite(quote.open))):
                return False, f"Missing timestamped quote: {name}"
            age = (now - quote.observed_at).total_seconds()
            if age < 0 or age > max_age or (self.epoch_start and quote.observed_at < self.epoch_start):
                return False, f"Quote outside freshness window: {name}"
            if name != "spot":
                previous = self.last_seen.get(name)
                if previous and quote.observed_at < previous[0]:
                    return False, f"Inconsistent quote timestamp: {name}"
        direction = self.direction(spot.ltp)
        expected = BiasDirection.BULLISH if slot.side == InstrumentSide.CE else BiasDirection.BEARISH
        if direction != expected:
            return False, "Market direction changed"
        candidate, opposite = quotes[slot.symbol], quotes[other.symbol]
        if abs((candidate.observed_at - opposite.observed_at).total_seconds()) > limit:
            return False, "Pair quote timestamps exceed freshness skew limit"
        candidate_open = self.opens[slot.symbol]
        opposite_open = self.opens[other.symbol]
        if (candidate.open is not None and candidate.open != candidate_open) or (
            opposite.open is not None and opposite.open != opposite_open
        ):
            return False, "Official open updated"
        primary, confirmation = self.legs.get(slot.symbol), self.legs.get(other.symbol)
        if not primary or not confirmation:
            return False, "Confirmation history unavailable"
        if min(primary.count, confirmation.count) < self.config.confirm_ticks:
            return False, "Confirmation incomplete"
        if any(leg.timestamp is None or (now - leg.timestamp).total_seconds() < 0 or
               (now - leg.timestamp).total_seconds() > limit for leg in (primary, confirmation)):
            return False, "Confirmation expired"
        if not (slot.average > candidate_open and candidate.ltp > candidate_open and candidate.ltp > slot.average):
            return False, "Candidate premium condition changed"
        if not (opposite.ltp < opposite_open and opposite.ltp < other.average):
            return False, "Opposite premium condition changed"
        return True, ""

    def on_spot_tick(self, spot):
        self.spot_ltp = spot
        bias = self.direction()
        if bias != self._last_bias:
            self.legs.clear()
            if self.winner_symbol is None:
                for row in self.rows.values():
                    row.update(confirmations=0, dual_confirmations=0, dual_confirmed=False,
                               cond1_open_vs_avg=False, cond2_ltp_vs_avg=False)
            self._last_bias = bias
        return bias

    def refresh_display_quotes(self, quotes) -> None:
        """Keep UI Open/LTP/condition flags current (e.g. while a trade is open) without touching strategy legs."""
        bias = self.direction()
        cand_side = (
            InstrumentSide.CE
            if bias == BiasDirection.BULLISH
            else InstrumentSide.PE
            if bias == BiasDirection.BEARISH
            else None
        )
        for sym, slot in self._by_symbol.items():
            q = quotes.get(sym)
            op = self.opens.get(sym)
            if q is not None and q.open is not None and op != q.open:
                op = q.open
                self.opens[sym] = op
            row = self.rows.get(sym)
            if q is not None and _positive_finite(q.ltp):
                cond1 = False
                cond2 = False
                cand_above_open = None
                crossed = None
                if cand_side is not None and op is not None:
                    avg = slot.average
                    if slot.side == cand_side:
                        cond1 = q.ltp > op
                        cond2 = q.ltp > avg
                        cand_above_open = cond1
                        crossed = (avg > op) and cond1 and cond2
                    else:
                        cond1 = q.ltp < op
                        cond2 = q.ltp < avg
                if self._status.get(sym) == "WAITING OPEN" and op is not None:
                    self._status[sym] = (
                        "Position open" if self.guard.state.value == "POSITION_OPEN"
                        else "Window completed" if self.guard.window_traded
                        else "Evaluating"
                    )
                if row is None:
                    self.rows[sym] = dict(
                        open=float(op) if op is not None else None,
                        ltp=float(q.ltp),
                        confirmations=0,
                        cond1_open_vs_avg=cond1,
                        cond2_ltp_vs_avg=cond2,
                        quote_fresh=True,
                        observed_at=q.observed_at.isoformat() if q.observed_at else None,
                        candidate_above_open=cand_above_open,
                        crossed_average=crossed,
                    )
                else:
                    row["ltp"] = float(q.ltp)
                    if op is not None:
                        row["open"] = float(op)
                    row["cond1_open_vs_avg"] = cond1
                    row["cond2_ltp_vs_avg"] = cond2
                    row["candidate_above_open"] = cand_above_open
                    row["crossed_average"] = crossed
                    row["quote_fresh"] = True
                    if q.observed_at is not None:
                        row["observed_at"] = q.observed_at.isoformat()
            elif row is not None:
                row["quote_fresh"] = False

    def evaluate_batch(self, spot, quotes, now, timeout):
        def fresh(q, limit):
            return (q and q.observed_at and _positive_finite(q.ltp)
                    and (q.open is None or _positive_finite(q.open))
                    and (self.epoch_start is None or q.observed_at >= self.epoch_start)
                    and 0 <= (now - q.observed_at).total_seconds() <= limit)

        age_limit = min(timeout, float(self.config.opposite_confirmation_max_age_seconds))
        if not fresh(spot, timeout):
            self.legs.clear()
            for row in self.rows.values():
                row.update(confirmations=0, dual_confirmations=0, dual_confirmed=False, quote_fresh=False)
            self._status.update(dict.fromkeys(self._by_symbol, "Waiting for fresh spot quote"))
            self.decision_reason = "Waiting for fresh spot quote"
            return
        bias = self.on_spot_tick(spot.ltp)
        if bias == BiasDirection.NEUTRAL:
            self.legs.clear()
            self.refresh_display_quotes(quotes)
            for row in self.rows.values():
                row.update(confirmations=0, dual_confirmations=0, dual_confirmed=False,
                           cond1_open_vs_avg=False, cond2_ltp_vs_avg=False)
            self._status.update(dict.fromkeys(self._by_symbol, "Waiting for direction"))
            self.decision_reason = "Waiting for direction"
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
            slots = (candidate, other)
            symbols = [s.symbol for s in slots if s.symbol]
            problem = None
            clear_legs = False
            if any(not s.resolved or not s.symbol for s in slots):
                problem = f"Pair offset {offset}: contract unresolved"
                clear_legs = True
            elif any(not (q := quotes.get(s.symbol)) or not q.observed_at or not _positive_finite(q.ltp)
                     or (q.open is not None and not _positive_finite(q.open)) for s in slots):
                problem = f"Pair offset {offset}: waiting for fresh quotes"
                clear_legs = True
            elif any(not fresh(quotes.get(s.symbol), age_limit) for s in slots):
                problem = f"Pair offset {offset}: waiting for fresh quotes"
            elif abs((quotes[candidate.symbol].observed_at - quotes[other.symbol].observed_at).total_seconds()) > age_limit:
                problem = f"Pair offset {offset}: quote timestamp skew exceeds limit"
            else:
                for symbol in symbols:
                    q = quotes[symbol]
                    prior = self.last_seen.get(symbol)
                    if prior and q.observed_at < prior[0]:
                        problem = f"Pair offset {offset}: inconsistent broker timestamp: {symbol}"
                        break
            if not problem:
                for symbol in symbols:
                    q = quotes[symbol]
                    if q.open is not None:
                        prior_open = self.opens.get(symbol)
                        if prior_open != q.open:
                            self.opens[symbol] = q.open
                            if prior_open is not None:
                                self.legs.pop(symbol, None)
                if any(symbol not in self.opens for symbol in symbols):
                    problem = f"Pair offset {offset}: waiting for official opens"
            if problem:
                for symbol in symbols:
                    if clear_legs:
                        self.legs.pop(symbol, None)
                    else:
                        leg = self.legs.get(symbol)
                        if leg is not None:
                            leg.count = 0
                            leg.timestamp = None
                    row = self.rows.get(symbol)
                    if row is not None:
                        row.update(confirmations=0, dual_confirmations=0, dual_confirmed=False, quote_fresh=False)
                    self._status[symbol] = problem
                decisions.append(problem)
                continue
            new_symbols = {s for s in symbols if self.last_seen.get(s) != (quotes[s].observed_at, quotes[s].ltp)}
            self.last_seen.update({s: (quotes[s].observed_at, quotes[s].ltp) for s in new_symbols})
            for slot in (candidate, other):
                sym = slot.symbol
                q = quotes[sym]
                op, avg = self.opens[sym], slot.average
                leg = self.legs.setdefault(sym, Leg())
                if leg.timestamp and (q.observed_at < leg.timestamp or (q.observed_at-leg.timestamp).total_seconds() > age_limit):
                    leg.count = 0
                new = sym in new_symbols
                if slot is candidate:
                    avg_gt_open = avg > op
                    first, second = q.ltp > op, q.ltp > avg
                    valid = avg_gt_open and first and second
                    if not avg_gt_open:
                        status = "Skipped: candidate average <= open"
                    else:
                        status = "Confirming candidate" if valid else "Waiting for candidate above open and average"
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
                                      crossed_average=valid if slot is candidate else None)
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
                      f"average={candidate.average} rule=open_above_avg_above freshness_limit={age_limit}s "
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
        result["expiry"] = self.expiry.isoformat() if self.expiry else None
        for row in result["ce"] + result["pe"]:
            row.update(trigger_level=None, level_eligible=False)
            row.update(self.rows.get(row["symbol"], {}))
        return result
