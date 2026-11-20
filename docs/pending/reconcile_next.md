# Reconcile: what it does now, and the owner's choices for later (2026-11-20)

## What is in place (report only)

- `apex/live/reconcile.py` compares the book's own picture of the account with the venue's:
  - the testnet copy, at the start of every pass (hourly and the fast watch's 5-minute limit passes), refused or not;
  - mainnet, at every readiness check (each armed pass and the hourly tick).
- It writes `state/hl_core_exec/<runner>/testnet/reconcile.json` and `state/mainnet/reconcile.json`.
- Each finding has a kind, a severity (ok, info, warn, alert) and a plain-English line:

| Kind | Severity | Meaning |
|---|---|---|
| matched | ok | The book and the venue agree. |
| size_mismatch | alert | Both hold the coin, at sizes more than half a lot apart. |
| unknown_position | alert | The venue holds a coin the book does not expect. |
| missing_position | alert | The book expects a coin the venue does not hold. |
| orphan_order | warn | One of our orders rests on the venue with no record of an intent to place it. |
| lost_intent | warn | An order was recorded as about to go, but the venue has no order and no fill under its id. |
| foreign_order | warn | An open order whose client id is not this book's. |
| inflight_resolved | info | An order that had no recorded outcome, now answered by the venue. |
| inflight_recent | info | An order with no outcome yet, under 2 minutes old: not judged. |
| inflight_unchecked | warn | An order with no outcome that could not be looked up. |
| book_unknown | warn | The book's expected positions could not be built. |
| venue_unreadable | warn | The venue's positions or open orders could not be read. |

- hl_status shows a line for every finding that is not `matched`.
- Warn and alert findings raise one owner alert per episode, through `hl_status.alert`.
  - The alert text names the kinds and coins, not the sizes, so a size that moves does not count as a new episode.
  - Mainnet alerts only while armed.
- In-flight records (`apex/live/inflight.py`) are written before every testnet and mainnet order and closed when the outcome is known.
  - A record left open is looked up on the venue at the next start (orderStatus by client id, then the fills).
  - The order is never sent again.
  - On mainnet, the record is the line that `sent_cloids.jsonl` already fsyncs before each send. Readiness never writes to that file; the outcomes it finds go in `reconcile.json` instead.

**Nothing reads `reconcile.json` to decide anything.** No order, hold, refusal or limit has changed.

## Options the owner can choose from later (each needs the owner's go; none is built)

1. **Hold new openings on a serious finding.**
   - On an alert-severity finding (size mismatch, unknown or missing position) in the start-of-pass report, the pass runs as limits-only: reductions and closes go, nothing new opens.
   - It would sit behind a switch file (e.g. `state/testnet/RECONCILE_HOLD`, or `"reconcile_hold": true` in `state/mainnet/config.json`).
   - It would clear itself once a pass finds the account matched.
   - Cost: a false finding (a fill that landed between two reads) holds one pass. The second-look retry that `check_owned` already uses would cut that down.
2. **Replace the testnet's all-or-nothing start refusal with the report.**
   - Today `check_owned` refuses the whole copy (REFUSED, until the owner deletes the file) for any difference at all.
   - Instead, it could refuse only on alert findings and carry on with warn findings, such as a foreign order on a coin the book does not trade.
   - This changes when the copy runs, so it is the owner's call.
3. **Adopt a position the book does not know (auto-fix, smallest form).**
   - When the venue's position is exactly explained by our own fills that were not counted (for example a record closed by reconcile as "fill"), the snapshot (owned.json, or mainnet's ledger) takes the venue's figure.
   - No order is sent.
   - The rule must never adopt a coin with no fill of ours behind it: that is a foreign or manual position, and stays the owner's to close.
4. **Close an unknown position (auto-fix, trading).**
   - A reduce-only close of a coin held with no fill of ours behind it.
   - Not recommended: it acts on positions the owner may have opened by hand, and on mainnet it moves real money.
5. **Cancel orphan or foreign resting orders.**
   - Orphans of ours could be cancelled by client id, because cancel-by-cloid is all the signer allows anyway.
   - Foreign orders should stay the owner's to cancel. `other_hosts_stops` already holds arming for another machine's stops.
6. **Stricter rule for opening orders on the testnet.**
   - Testnet orders still go when their in-flight record cannot be written (the failure is noted in the pass status as `inflight_error`).
   - Mainnet refuses an opening order it cannot record, as before.
   - Making the testnet match mainnet changes order behaviour only when the disk fails.

## Not covered

- Exchange-side protective stops (`exch_stops.sync`) write no in-flight records. Each pass reads them from the venue's open-order list and keeps their own record in `exch_stops.json`. Reconcile counts the stops in that record as intents.
- The HYPE spot leg is not compared: on the testnet it lives on the paper shadow, and on mainnet the hedge is off.
- Reconcile's fill history is read up to 10,000 fills a reading. Beyond that, the book reads as `book_unknown` (warn), never as a guess.
