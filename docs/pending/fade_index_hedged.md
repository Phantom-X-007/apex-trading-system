# Registration: `fade_index_hedged`, the weekend fade held at its stress size with its US single-stock net hedged in `xyz:XYZ100` instead of cut, judged on forward weekends (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21, before any run of this rule. Drafted as audit idea 10 (docs/pending/audit_fade_index_hedged.md). Code: `apex/fade_index_hedged.py` on
`apex/fade_forward.py`; tests `tests/test_fade_index_hedged.py` (synthetic data only). Uses `hl_xyz.fade_event`'s new optional `legs_out` argument.

## What it tests

Whether bounding the fade's market exposure with an index hedge, rather than by shrinking the whole fade, gives more return at no worse risk. In stack_core
the fade is stress-sized (`stack_exec.fade_stress_scale`, x 0.267 at one times capital) and then cut by `stack_exec.net_caps`' 0.10 net builder cap, because
its legs lean one way (69 % sold after a rise, HL_EDGE 15). On 2026-11-15 the testnet's fade legs summed to about 0.07 gross, about 7 % of the size scored.
Not tested before: `stack_guard` (74) and the `multi_fade` levels change size; nothing hedges the net.

It also answers a mechanism question: if the fade's edge is the whole market's weekend move snapping back, the hedge removes it; if it is each book's own
pressure, the hedge keeps it.

## Mechanism and counterparty

The fade's counterparties are as before (weekend traders in thin builder books, paid out by the oracle snap). The hedge leg is a cross-margin index perp
(`xyz:XYZ100`, openable on mainnet, HL_EDGE 86), held over the same window.

## Why forward only

As for `fade_cross_only` (HL_EDGE section 11's commitment; the weekends since 2026-11-06 were read by the plain fade's forward record). Counted weekends start
Sunday **2026-11-29** (`fade_forward.FORWARD_FROM`).

## The rule

The legs are `weekend_fade`'s (one times capital, through `hl_xyz.fade_event`, `delist_exit` on), times `fade_stress_scale`. Then:
- **capped (the comparator, as stack_core holds it):** `net_caps` on the stress-sized legs: the whole fade scaled so |net builder exposure| <= 0.10.
- **hedged (the rule):** the US single-stock legs keep their stress size; minus their net is held in `xyz:XYZ100` from Sunday 20:00 to Monday 04:00 UTC at
  XYZ100's fee, slippage by rank (twice on the way in, as every leg) and funding as paid. The other legs (indices, commodities, FX, ETFs, non-US shares) keep the
  0.10 net cap on their own net, as no index perp hedges them. XYZ100's own fade leg, if it has one, is netted with the hedge and pays cost on the net position.
  A weekend without an XYZ100 price at entry and exit is held as the capped book (counted, reported).
- **stress (reported):** the stress-sized legs with no cap and no hedge.
- **US single stocks:** `hl_angles.stock_columns`, less `venue_calendar.NOT_US_STOCK` and `hl_xyz.NIGHT_LOCAL`. Both lists are readings of the names, unverified.
- **One bar late:** the move read to Sunday 16:00. **Double cost:** every leg's cost and the hedge's x 2. Standard fee: reported.

## The control

The capped book on the same weekends (the comparison the bar is about), and a random side per leg through the hedged construction, **200 draws**, seed 20261127.

## The bar, on the forward weekends (fixed now)

The draft's "Sharpe above the capped book's at a matched worst weekend" is degenerate (scaling moves no Sharpe and matches the worst weekend by construction),
so it is replaced here, before any run, by conditions that each say something. Opened once by `python -m apex.fade_index_hedged run --open-holdout`, with
the same guard as `fade_cross_only` (recorded in `reports/fade_index_hedged_holdout_opened.txt` first; kept in `reports/fade_index_hedged_verdict.json`). All of:
1. hedged Sharpe above the **capped book's** on the same weekends;
2. hedged mean weekend return above the capped book's (the point of the change is more return at bounded net);
3. hedged Sharpe above **0.5**;
4. hedged worst weekend no worse than **-4 %** of equity (`FADE_STRESS_LOSS`, the budget the stress sizing exists to keep);
5. one bar late above zero; 6. double cost above zero;
7. above the random-side control's **95th percentile**; 8. at least 15 traded weekends.
DSR reported at the run-time trial count; not expected to clear 0.90.

## What runs before the verdict

`python -m apex.fade_index_hedged run`: the build check on the seen dates, returns and positions only: the loop equals `weekend_fade`; the stress book equals
`weekend_fade` x 0.2667 on every traded weekend; on every hedged weekend the US single-stock legs plus the hedge net to zero and the remaining net is within
0.10. Then the forward counts. No Sharpe of this rule is computed on a seen date.

## What a pass would and would not justify

A written proposal to replace the fade's net cap with the index hedge in `stack_exec`, shipped OFF behind a flag, with the owner's go. A pass alone changes nothing.

## Weak points known now

- The hedge costs a round trip every weekend, and XYZ100's oracle is shut at the same time as the stocks', so its own weekend move is part of what it pays.
- XYZ100 is a Nasdaq-100 proxy; a stock outside it is hedged with the wrong index.
- The US-stock list is a reading of names.
- 26 weekends; the worst-weekend condition can be decided by one event.

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/*` (what `hl_xyz.load` reads), including `xyz:XYZ100`'s 4-hour bars and funding.
