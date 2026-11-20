## `funding_exits`: three exit rules for the hedged cross-venue funding gap (cluster 287 provisional, registered 2026-11-20 before any of it was run, and before cluster 270 itself has run)

For the main agent to merge into docs/HL_EDGE.md and raise the trial count. Code: the "exits for the funding gap" section of `apex/cross_venue.py` (`python -m apex.cross_venue exits`), tests `tests/test_funding_exits.py`. Written in the cloud, which has no data, so nothing has been run. Cluster 270 stopped on 2026-11-19 for want of Bybit data, so neither its result nor any of this has been seen. The cluster number is the next free one after 286 if no other registration takes it first.

**Why a new cluster, not a variant of 270.** HL_EDGE registers exit rules on a running trade as clusters of their own: 277 `leg_exits`, 279 `exit_suite` and 280 `exit_learn` each tested exits on cluster 57's sleeves as a new cluster with one trial per rule. The one variant read under an earlier cluster's registration (274 with 275's gate) was written into that registration before it ran. Section 100 says nothing of the kind for 270, so this follows 277.

**What was done before.** Twelve fixed, trailing, per-market and learned exits on the unhedged carry, momentum and trend sleeves all failed (clusters 277, 279, 280): the leg that runs is the leg that earns. Those were one-legged directional books. This trade is market-neutral by construction: it earns a funding gap and pays the basis. Its P&L is mostly carry, and a gap that closes or reverses stops paying, so whether to hold to the next Monday is a different question.

**What it tests.** Whether any of three exits, added to cluster 270's `funding_gap` entries as registered, beats holding to 270's own Monday re-test.

**The trade, unchanged from 270.** Per coin on two venues (Binance-Bybit, Binance-Hyperliquid, Bybit-Hyperliquid): on Mondays, short the venue whose last-7-day funding is higher and long the other, with equal dollars. The trade is taken only when the last week's gap is at least twice the four legs' round trip, and is re-tested each Monday. Weights are 1 over the number of coins 270 holds, and each pair is at 270's 10 % volatility target.

**What this changes in the accounting, for base and rules alike: each venue's own funding clock.**
- Settlement record where one exists: Binance's settlement-level files in `data/funding_raw` (`python -m apex.cap_switch download`), which carry the switch to 4-hourly and hourly, and Hyperliquid's hourly record in `data/hl/carry`.
- Elsewhere, the day's recorded sum is spread over that day's settlements from `apex/venue_profiles.settlements`, using the symbol's interval from `apex/venue_recorder.interval_of` where recorded. That is today's interval applied to every date, and the profile's default otherwise.
- A position held from one daily close to the next pays the settlements after the first close and up to the second, as `hl_xyz._held_funding` counts them.
- Costs per side are each venue's taker fee from `apex/venue_profiles` (the same numbers as 270's `TAKER_BP`; a test keeps them in step) plus 2 bp of slippage.
- 270's own reading uses daily sums. The base here is 270's rule on the venues' clocks, and every rule is compared with that base.

**The rules** (constants in `apex/cross_venue.py`), each on its own and checked at each daily close:
- `cover_rt`: out once the position's P&L since entry, funding included, reaches two round trips of the four legs. That pays its own way in and out plus X, where X is one more round trip.
- `flip3`: out once the gap (A's latest settled rate less B's, each annualised on its own interval, `venue_profiles.annualised`) has been against the position at 3 settlements in a row. The settlements are counted on the slower leg's clock and must start after entry. At 8 hours that is one day.
- `time14`: out 14 days after entry, whatever the gap says.

After an exit the coin is flat until the first Monday close after it at which 270's rule holds it again, on either side. A closed leg's weight is not handed to the others.

**The control.** As in cluster 277: for each rule, the same number of exits, at held days drawn at random inside the judged dates, 20 draws. The same re-entry applies.

**The bar, on development** (270's crypto dates, 2022-06-01 to 2024-12-31). Each rule against the base at the same size (the base's own leverage applied to both):
- the daily difference has a mean above 0 with t of 2 or more;
- the rule's Sharpe is above the random-exit mean plus 2 sd;
- the difference stays above 0 at double cost.

**The holdout** is 270's, 2025-01-01 to 2026-10-31. A rule's holdout opens once, only for a rule that passed development, and only after 270's `funding_gap` has passed its own development and opened its own holdout. This module checks `reports/cross_venue.json` and `reports/cross_venue_holdouts_opened.txt`. An exit is not a second chance for a trade that failed, and opening these first would read 270's locked dates before 270 does. The dates differ from the two-thirds split asked for on purpose, so that 270's locked period stays locked.

**Known weaknesses.**
- Prices are daily closes, so exits happen only at a close. A day's intraday basis is not seen.
- Where no settlement record exists, only the timing within the day is modelled. The amount is the venue's daily sum.
- `interval_of` knows today's interval only.
- Hyperliquid's record covers the five coins in `data/hl/carry`, as in 270.

**Passing changes nothing traded.** The cross-venue trade has no runner, and any runner or exit is a further registration and the owner's decision.

**One cluster, three trials** (one per rule). Trial count +3.
