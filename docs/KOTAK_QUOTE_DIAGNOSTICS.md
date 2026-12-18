# Temporary Kotak PAPER quote diagnostics

This capture is disabled by default and is wired only to the Kotak data source in PAPER mode. It does not modify broker quotes, timestamps, strategy conditions, confirmation counts or order safeguards. Choose at least one exact CE symbol and one exact PE symbol from the active pool. Use the same strike and expiry to inspect a pair.

Set these environment variables on the PAPER engine before starting it:

```text
KOTAKNEO_QUOTE_DIAGNOSTICS=true
KOTAKNEO_DIAGNOSTIC_SYMBOLS=NIFTY_EXAMPLE_CE,NIFTY_EXAMPLE_PE
KOTAKNEO_DIAGNOSTIC_DURATION_SECONDS=180
```

Replace the example symbols with actual trading symbols (letters, digits, `.`, `_`, and `-` only, ending in `CE` and `PE`). Duration must be 120–300 seconds. The timer begins on the first selected-contract observation or evaluation. Start the engine with its normal PAPER deployment procedure; do not start a second competing engine. The selected contracts must be subscribed during the capture; otherwise there may be no broker records.

The file is created under `backend/data/diagnostics/` as `kotak-quotes-<random>.jsonl` (in the supplied container image: `/app/backend/data/diagnostics/`). Copy it out before removing a container unless that directory is mounted persistently. The output is excluded from Git and Docker build contexts. Set the opt-in back to false for subsequent runs. Capture automatically stops at the duration limit; `capture_complete` includes the number of records dropped if the bounded write queue filled. An abruptly stopped process may not produce this marker.

`broker_quote` records contain only the selected contract, numeric LTP, allowlisted timestamp/sequence fields, the field actually selected by the adapter, parsed time and local receipt time. Sequence values are recorded only when numeric. `selector_decision` records report the engine-poll, selector, entry-revalidation or pre-dispatch phase, current normalized observation, the selector's previously accepted timestamp/LTP, the actual status or rejection reason, and timestamp comparison. Correlate records by contract and timestamp; raw observations can be rejected before reaching the selector. Decision timestamps are local diagnostics only and are never substituted for broker timestamps. No headers, credentials, account IDs, instrument tokens, full payloads or URLs are written.

Verify the output yourself before sharing it. Treat market-data files as private operational data and remove them when no longer needed. A synthetic test or successful capture alone does not prove a root cause; compare multiple consecutive real CE and PE records, timestamp precision and any sequence identifiers, selector decisions and quote ages.
