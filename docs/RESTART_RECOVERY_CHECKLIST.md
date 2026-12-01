# Restart recovery validation checklist

## Safety invariants
- [ ] Broker positions and complete order book both fetched successfully before entries.
- [ ] API errors/timeouts mean UNKNOWN and block entries; never infer flat.
- [ ] Position identity is exchange + exact trading symbol; signed quantity must match.
- [ ] Every active broker order is linked to a local SQL order row.
- [ ] Every local active/UNKNOWN order is found at broker by broker order ID.
- [ ] Ambiguous submissions without broker IDs block entries and retries.
- [ ] More than one active trigger-based SELL protective order is a hard mismatch.
- [ ] Open SQL position is adopted with persisted entry, quantity, SL, target and high-water mark.
- [ ] Existing active SL is linked, not duplicated.
- [ ] Replacement SL is allowed only after successful order-book query proves no active SL and SQL has no unresolved SL submission.
- [ ] If SL placement is ambiguous, no second SL is sent.
- [ ] Entry guard is seeded with today's prior entry count and open-position state.

## Required test scenarios before LIVE
1. SQL open position + matching broker position + matching active SL: adopt position, preserve SL ID, place zero new SL orders.
2. SQL open position + matching broker position + no active SL: place exactly one protective SL.
3. Same as #2 but broker order book times out: place zero SL orders; lock entries.
4. Existing SL has UNKNOWN/ambiguous local submission: place zero replacement SL orders.
5. Two active broker trigger SELL orders: report duplicate protection and lock entries.
6. Broker position absent but SQL position open: mismatch and lock entries.
7. Broker position exists but SQL position absent: mismatch and lock entries.
8. Signed quantity mismatch or exchange/symbol mismatch: lock entries.
9. Active broker order without SQL row: lock entries.
10. Local active order missing from broker order book: lock entries.
11. Process starts after entry window with an open position: still reconcile and adopt/manage it; do not allow new entries.
12. Broker positions/order-book API failure: lock entries and keep retrying reconciliation; never treat as flat.

Do not enable LIVE until all scenarios pass against a broker sandbox/paper environment and then a broker-approved controlled validation.
