"""Short-lived, allowlisted PAPER market-data diagnostics. Never records headers or payloads."""
import json
import logging
import os
import queue
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger("TradeBot.KotakQuoteDiagnostics")
_NUMBER = re.compile(r"^-?\d{1,20}(?:\.\d{1,9})?$")
_TIME = re.compile(r"^[0-9TtZz:+. -]{1,40}$")
_SYMBOL = re.compile(r"^[A-Z0-9._-]{1,64}(?:CE|PE)$")
_TIME_FIELDS = ("lstup_time", "last_updated", "timestamp", "last_traded_time")
_SEQ_FIELDS = ("sequence", "sequence_number", "sequence_no", "seq", "update_id")


def _safe(value, pattern):
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    value = str(value)
    return value if pattern.fullmatch(value) else None


class QuoteDiagnostics:
    def __init__(self, symbols, duration_seconds, directory):
        self.symbols = {s.strip().upper() for s in symbols.split(",") if s.strip()}
        if len(self.symbols) < 2 or not all(_SYMBOL.fullmatch(s) for s in self.symbols):
            raise ValueError("Diagnostic symbols must contain explicit CE and PE contract symbols")
        if not any(s.endswith("CE") for s in self.symbols) or not any(s.endswith("PE") for s in self.symbols):
            raise ValueError("Diagnostic symbols must include both CE and PE")
        if not 120 <= duration_seconds <= 300:
            raise ValueError("Diagnostic duration must be between 120 and 300 seconds")
        self.duration = duration_seconds
        self.path = Path(directory) / f"kotak-quotes-{uuid4().hex}.jsonl"
        self.queue = queue.Queue(maxsize=2048)
        self.started = None
        self.dropped = 0
        self.thread = threading.Thread(target=self._write, name="kotak-quote-diagnostics", daemon=True)
        self.thread.start()

    def _record(self, symbol, event):
        if symbol not in self.symbols:
            return
        now = time.monotonic()
        if self.started is None:
            self.started = now
        if now - self.started > self.duration:
            return
        try:
            self.queue.put_nowait({"event": event[0], "contract": symbol, **event[1]})
        except queue.Full:
            self.dropped += 1

    def raw(self, symbol, row, selected_field, parsed, received, rejection_reason=None):
        fields = {key: _safe(row.get(key), _TIME) for key in _TIME_FIELDS}
        sequence = {key: value for key in _SEQ_FIELDS if (value := _safe(row.get(key), _NUMBER)) is not None}
        self._record(symbol, ("broker_quote", {"raw_ltp": _safe(row.get("ltp"), _NUMBER), **fields,
                     "sequence_fields": sequence, "selected_timestamp_field": selected_field,
                     "parsed_timestamp": parsed.isoformat() if parsed else None,
                     "local_receipt_time": received.isoformat(), "adapter_rejection_reason": rejection_reason}))

    def decision(self, symbol, quote, previous, reason, status=None, phase="selector"):
        comparison = None
        if quote and quote.observed_at and previous:
            if quote.observed_at < previous[0]:
                comparison = "timestamp moved backwards"
            elif quote.observed_at == previous[0]:
                comparison = "same timestamp with changed LTP" if quote.ltp != previous[1] else "duplicate timestamp and LTP"
            else:
                comparison = "timestamp advanced"
        self._record(symbol, ("selector_decision", {
            "ltp": _safe(quote.ltp, _NUMBER) if quote else None,
            "parsed_timestamp": quote.observed_at.isoformat() if quote and quote.observed_at else None,
            "local_decision_time": datetime.now(timezone.utc).isoformat(),
            "previous_accepted_ltp": _safe(previous[1], _NUMBER) if previous else None,
            "previous_accepted_timestamp": previous[0].isoformat() if previous else None,
            "rejection_reason": reason,
            "timestamp_comparison": comparison,
            "decision_status": status,
            "phase": phase,
        }))

    def _write(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                while True:
                    try:
                        item = self.queue.get(timeout=1)
                    except queue.Empty:
                        if self.started is not None and time.monotonic() - self.started > self.duration:
                            break
                        continue
                    if item is None:
                        break
                    output.write(json.dumps(item, separators=(",", ":")) + "\n")
                    output.flush()
                output.write(json.dumps({"event": "capture_complete", "dropped_records": self.dropped}) + "\n")
        except OSError as exc:
            logger.warning("Quote diagnostics unavailable (%s)", type(exc).__name__)

    def close(self):
        self.queue.put(None)
        self.thread.join(timeout=5)
