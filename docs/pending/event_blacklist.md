# Registration: `event_blacklist`, failed event shorts as a risk filter on `carry_cap` (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-20, before any run of this rule. Drafted as idea 1 of docs/pending/autopsy_new.md; the owner said build it. Code: `apex/event_blacklist.py`,
tests `tests/test_event_blacklist.py` (synthetic data only). Nothing here has been run on real data.

## What it tests

Whether the days that three failed event shorts picked out are days on which a **long** in that coin loses, so that taking those longs out of the working carry
book improves it. `warned_short` (204) and `leverage_cut` (207) failed only because a hedged short on any thin coin also earned on those days (controls 0.51 and
0.63), and `upbit_listing` (197) survived on Binance's list (the median coin lagged BTC by 6 to 11 % over 14 days) but had too few events on this venue. None of
them asked the narrower question. This trades no event: it removes positions.

Not ruled out by earlier registrations: 204 and 207 ruled out "the opposite" (a long on the event) and 207 "raises as a long"; this is neither. It is not another
floor, hold or cut size of the shorts either, as no short is taken.

## The rule

- **The book:** `carry_cap` exactly, as `apex.hl_plus.capped_book(hl_weights(sig, D, top=100), D)` builds it (cluster 141, and the base of 142 to 144): seven
  weekdays, this venue's 100 largest, `-binance_funding` summed over 7 days, inverse volatility, sized by the book's own trailing volatility (`hl_hold.vol_scale`),
  then no coin past 5 % of capital, this venue's taker, slippage and funding (`hl_angles.hl_net`). Panel: `hl_search3.extended_panel(HL_HOLD[1])`.
- **The events**, each dated by the UTC day it became public and so known at that day's close, read onto this venue's names by `hl_flow.to_venue`
  (Binance's 1000PEPE is kPEPE here):
  1. a Binance monitoring tag or spot delisting notice on the coin (`hl_notice.notice_sides`, 204's titles, `data/notices/notices.parquet`);
  2. a Binance notice lowering the perp's maximum leverage (`hl_notice.cut_sides`, 207's, `data/notices/leverage.parquet`); a raise is no event;
  3. the coin's first day on Upbit's won market (`hl_wide.listing_sides`, 197's; a market there when Upbit's record starts is no event).
  No liquidity floor and no minimum age are applied to the events (`age=0`, every coin eligible): those were the shorts' trading rules, and the carry book's own
  list decides what is held.
- **The filter:** after an event on day d, the coin's position at the closes d to d+13 (14 days, the shorts' hold) is set to zero **if it is long**. Shorts are
  untouched. The zeroing is applied after the vol scale and the 5 % cap (`capped_book`'s `keep` mask, added 2026-11-20 with no change to its default), so the weight
  removed is given to no other coin, and the vol scale is carry_cap's own.
- **A day late:** signal and events both read one day later (`hl_weights(..., delay=1)`, suspension shifted a day). **Double cost:** `hl_net`'s costs times 2.

## The control

For each suspension that bites (a run of suspended days on one coin is one leg, however many events made it, so two notices a day apart count once; it bites if the
coin is long at some close inside it), a coin drawn at random among the book's longs at that leg's first long close, not itself suspended by an event and not already
drawn there, has its long legs set to zero from that close to the real leg's end. Same number of legs, same days, same book, same scale. **30 draws**, seed 20261120.

## The bar, on development (`HL_DEV`, 2023-06-13 to 2025-06-30)

All of:
- Sharpe above carry_cap's, both as recorded (1.52) and as computed on the same panel in the same run, whichever is higher;
- annual return (compounded) not lower than carry_cap's on the same dates;
- Sharpe a day late above zero, and at double cost above zero;
- Sharpe above the control's mean plus 2 sd;
- at least 20 suspended long legs on development (tightened from the draft, as 204 and 207 each needed 20 events). Fewer and it fails as under-powered.

## The holdout

`HL_HOLD`, 2025-07-01 to 2026-09-30, opened **once** by `python -m apex.event_blacklist run --open-holdout`, which refuses unless development passed and records the
opening in `reports/event_blacklist_holdout_opened.txt` before reading it. It survives on the same checks as development, with carry_cap's recorded holdout Sharpe
1.96 (or the computed one, if higher), at least 20 legs, and the control on the holdout dates. **carry_cap has been seen on these dates** (and the volume seam fix of
2026-11-20 can move carry_cap's own holdout figure a little), so a pass is weak: it earns a forward paper run beside carry_cap from the day it passes, and changes no
running book.

## Weak points known now

- Monitoring tags begin in October 2023 and leverage cuts rose sharply in 2025, so development holds fewer events than the holdout.
- The events are Binance's and Upbit's, read onto this venue by name: a coin listed here but never on Binance has no event, and a same-ticker different token would be
  mis-mapped.
- A filter that removes longs makes the book net short on those days; the control removes the same number of longs, so a pass must beat that, not just the drift.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes to 293 (or the next free number) when merged.

## Data on the PC

`data/hl/d1/*.parquet`, `data/hl/funding_recent/*.parquet` and `data/hl/stats/{daily_usd_volume_by_coin,funding_rate,hlp_positions}.parquet` (what `extended_panel` reads),
`data/universe/*.parquet` (Binance funding by `binance_funding`, and `load_universe` for Upbit's listing ages), `data/notices/notices.parquet`,
`data/notices/leverage.parquet`, `data/wide/upbit/*.parquet` (`hl_wide.upbit_panel`, from `python -m apex.data.wide`).
