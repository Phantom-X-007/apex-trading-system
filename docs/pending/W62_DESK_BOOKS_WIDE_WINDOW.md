# W62 A2: desk books on a wider reading window and an allMids fallback (proposal, separately labelled books)

Status: **proposal for the main agent to register in docs/HL_EDGE.md** (agents do not edit HL_EDGE.md or `apex/trials.py`). Nothing here
changes the 14 scored desk books of section 46. Written 2026-12-04, before any reading of these variants.

## Why this is a proposal and not a code change

`apex/desk_books.py` decides once a UTC day from the 23:00 hour, with the 22:00 and then 21:00 hours standing in, before 12:00 UTC
(`STAND_IN_H = 2`, `LAST_HOUR = 12`). That window is part of the **registered design** (docs/HL_EDGE.md section 46, "registered
2026-11-11, before the first decision"; the module docstring quotes it). Widening it on the scored books would change a registered rule
after results were seen. So the scored books keep the window, and the wider window runs as **new books under new names**.

What did change in code (PR W62 A, Lane A, no rule change):
- `apex/desk_books.signals(..., stand_in_h=STAND_IN_H)`: a parameter whose default is the registered value. Only a separately registered
  book may pass another value. Every hour tried is at or before the reading hour, so any value is causal
  (`tests/test_w62_a2_desk_book_misses.py::test_a_wider_stand_in_window_only_reads_hours_at_or_before_the_reading`).
- `state/desk_books/misses.jsonl`: one line per (day, status) for a day that was not decided. `missed_days()` lists the days lost for
  good (deadline passed, no book decided) with the last reason seen, and `status_line()` names them. A day past 12:00 UTC is still
  never decided afterwards, even when the tape for it turns up later.
- Recorder starvation, the cause of the losses since 2026-11-21, is fixed at the source in the same PR (`apex/hl_recorder.py`: 3 GB hard
  floor instead of 20 GB, warn below 20 GB, loud skip, size-capped rotation).

## Proposed books (register before the first decision; forward only, never backfilled)

### A. `<book>_w6`: the same 14 books on a six-hour reading window

- Clock: unchanged (once a UTC day, first hourly tick after the tape lab has built the 23:00 hour, not after 12:00 UTC).
- Reading: the 23:00 hour; if fewer than 12 coins are eligible there, the 22:00, 21:00, 20:00, 19:00 and then 18:00 hours stand in
  (`stand_in_h = 5`: **18:00-23:00 UTC, six hourly bars**). The wallet snapshot is the newest of those six hours. Every value read is
  at or before 23:59:59 UTC of the day before the decision, and the decision is at 00:00 UTC or later: causal by construction.
- Signals, holding band, prices (allMids at the decision), 7 bp cost, recorded funding (missing hours charged the window mean and
  counted), unpriced closes: exactly as section 46 and its amendments (47, 48, 51, 56, 57).
- Journal: `state/desk_books_w6/journal.jsonl`, never mixed into `state/desk_books/`. The scored section 46 books and their reads are
  untouched.
- Start: the first decision after registration. No earlier day is decided or reconstructed.

### B. `<book>_mids`: wallet-only books with no tape dependency

The five books whose signal is the wallet snapshot alone (`whale_follow`, `whale_edge`, `whale_fresh`, `whale_breadth`, `lever_fade`)
need the tape only for the eligible-coin list. Fallback, used only when the tape gives fewer than 12 eligible coins in the window:

- Eligible coins: crypto perps (no `@` spot, no `:` builder dex) present in the venue's public `allMids` read **at the decision**, with
  a finite positive mid, and with a wallet-book value in the snapshot (`wallet_book.MIN_HOLDERS` holders as today). At least 12 or flat.
- Wallet snapshot: the newest hourly snapshot at or before 23:00 UTC of the day before the decision (never one taken after 23:59:59).
- Funding: as section 56 (a missing hour is charged the coin's mean recorded rate and counted; no recorded hour, nothing, counted).
- Journal: `state/desk_books_mids/journal.jsonl`, labelled `universe: "allmids_fallback"` on each line that used it.

### Forward-only rules for both

- A day whose 12:00 UTC deadline passed undecided stays missed: it is listed as missed, never decided from tape that arrived later.
- Nothing is reconstructed from history. If an analysis ever replays a past day under these rules, every such line carries
  `"reconstructed": true`, lives outside the journals above, and is excluded from every forward statistic and look.
- Reading: as section 46 (t >= 3.9 and positive halves at 28, 56, 112, 182 scored days). Reads to add to the count: 14 `_w6` books
  plus 5 `_mids` books at four looks = 76 reads. The main agent sets the trial count when registering.

## Wiring sketch for the main agent (after registration)

1. Add `STAND_IN_H_W6 = 5` and a `decide(..., state=Path("state/desk_books_w6"), sig=partial(signals, stand_in_h=STAND_IN_H_W6))` call
   in the hourly tick (this touches `scripts/fund_tick.py`, which only the main agent edits).
2. For `_mids`: a `signals_mids(row, p, mids)` that builds the universe above and returns only the five wallet books; a separate state
   folder; a test that changing any hour after 23:00 of the reading day changes nothing.
