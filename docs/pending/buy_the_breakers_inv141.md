# `buy_the_breakers`: the inverse of `shock_cross_section` (HL_EDGE 141), judged only on 141's unopened holdout (one trial)

**Registered 2026-11-29, before any holdout return is read.** Module `apex/buy_the_breakers.py` (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`), tests `tests/test_roc_reset_and_breakers.py`. Agents do not edit `docs/HL_EDGE.md` or `apex/trials.py`:
the main agent merges this draft and raises the count.

## Why this registration exists (the lock and why it no longer applies)

HL_EDGE 141 (`shock_cross_section`, cluster 311, registered 2026-11-21) said: "**The opposite (buy the breakers) is not tried.**"
Its development run (2026-11-21 06:21 UTC) failed with the sign reversed: 2020-01..2023-12, 142 events, mean net -0.47 % an event,
t -5.51; a day late -0.51 %, double cost -0.67 %; random-legs control -0.20 %, no-shock control -0.18 %. After a BTC shock hour, the alts
that broke outperformed the ones that held over the next 12 hours. The holdout (2024-01..2026-10) stayed unopened.

**The lock is lifted by the owner's directive of 2026-11-28** (APEX master strategy file v3, "Owner decisions recorded 2026-11-28" and
the end of section 14C, item 1, confirmed by the owner 2026-11-28): "Buy the breakers" (the inverse of 141) may be registered. "Because
development data for 141 has been seen, the inverse is judged **only** on 141's unopened holdout (2024-01..2026-10) plus forward events
from the day it's switched on." This file is that registration. It never re-scores 141's development with a looser bar.

## What it tests

Whether, in the 12 hours after an hour in which BTC falls 2.5 % or more, a dollar-neutral book long the alts that fell most and short
the alts that fell least earns money net of Hyperliquid costs and funding, on data no return of this question has been computed on.

Mechanism (stated as a hypothesis, the reverse of 141's story): the coins that broke were sold by forced and panic sellers through the
shock hour beyond what their beta to BTC justifies; that overshoot is paid back in the following hours (liquidity providers who absorb
the forced flow are paid by the rebound). Nobody named is forced to trade after the hour.

## The rule: 141's rule with the legs swapped

Every constant is 141's, read from `apex/shock_cross.py` (imported, not copied), so the inverse is exact:

- **Shock hour:** bar `h` with `ln(BTC close h / BTC close h-1) <= ln(1 - 0.025)`, BTC from `data/hourly/hours/BTCUSDT.parquet`,
  open-labelled 1-hour bars; a shock within 24 h of the last event is not a new event.
- **Universe at `h`:** the period's `data/lab` coins other than BTC with a bar at every hour `h-1 .. h+14`, a first bar at or before
  `h - 30 days`, and a 30-day volatility (720 hourly log returns ending at `h`, at least 480). At least 8 coins, else skipped and counted.
- **Rank:** each coin's `ln(close h / close h-1)`; thirds, `k = n // 3` (ties by column order, as 141).
- **Legs (the only change): long the `k` lowest (the breakers, fell most), short the `k` highest (the holders, fell least).**
  Inverse 30-day volatility within each leg, each leg 0.5 of capital: dollar-neutral at 1x gross. Exactly `w_inverse = -w_141`.
- **Trade:** entry at the close of `h+1`, exit at the close of `h+13` (12 hours). **One bar late:** `h+2` to `h+14`.
- **Taker costs (judged):** each side on every leg, 4.5 bp (`hl_edge.PERP_TAKER_BP`) plus 2 bp for a coin among the ten largest Binance
  perps by 30-day mean quote volume on the last complete day before entry, else 6 bp (`SLIP_LARGE_BP` / `SLIP_SMALL_BP`). **Double cost:**
  twice that.
- **Funding:** as 141 and its 2026-11-21 amendment: `data/funding_raw` settlements inside its span, else `data/universe`'s day sum / 24,
  else `bayes_v2.funding` (units checked against the other two first; the run refuses if they disagree). A long pays a positive rate, a
  short receives it. More than 2 % legs without funding and the run refuses.
- **Maker-only sensitivity (reported, not judged):** 1.5 bp a side on every leg, no slippage, funding as above. A maker fill in the hour
  after a crash is not assured and its adverse selection is not modelled, so it cannot carry the verdict.

## The controls (141's, on the inverse)

1. **Random legs:** the same events and leg sizes, coins assigned to the two legs at random from the event's universe, weights as the
   rule, legs then swapped as the rule. 200 draws, seed 20261129, each from `(seed, 1, draw, event hour)`.
2. **No shock:** the inverse rule at hours where `|BTC's hourly return| < 1 %`, one per event per draw from the event's calendar month,
   not within 24 h after any shock hour, with a full universe; 200 draws, each from `(seed, 2, draw, event hour)`. This asks whether
   "long the losers of the hour" pays without the shock.

## The bar, on the holdout only (2024-01-01 to the end of `data/lab/y2026`; shocks through BTC's last hour in `data/hourly/hours`)

141's holdout conditions 2 to 6, unchanged, with no minimum count:
1. mean net per event **above zero with t of 2 or more** over events;
2. **above control 1's mean plus 2 sd**, and **above control 2's mean**;
3. **above zero one bar late**;
4. **above zero at double cost**;
5. maximum drawdown of the event book (1x gross per event, compounded in event order) **under 10 %**, and the block-bootstrap
   95th-percentile drawdown of its daily record, scaled to 10 % annual volatility, **under 25 %** (`PORTFOLIO_GATES`).

The scale to 10 % volatility is one constant taken from the inverse's development record (as 141 took its own), so the holdout's
drawdown is not scaled with holdout data.

Reported with it: the event count, shocks skipped, median universe, mean gross, cost and funding, hit rate, the daily record's Sharpe
(`sqrt(365)`), its maximum drawdown at 10 % volatility, beta to BTC, the maker-only figures, PSR and DSR at
`apex.trials.REGISTRY_TRIALS` read at run time (320 at this writing; this draft adds one), and every event's net.

**In-sample reference, not evidence:** the inverse on 141's development (2020-01..2023-12, seen) is computed and printed beside it,
labelled as seen. It is arithmetic on a record already read; it does not enter the verdict.

## Opening the holdout

`python -m apex.buy_the_breakers run --open-holdout` runs the build check (data/lab's open labels against Binance's archive 1-hour klines
for BTC in the first whole month of each holdout folder, **from the archive files already on disk**: `data/shock_cross/archive/*.parquet`
or `data/archive/futures_um/BTCUSDT/1h/*.zip`; a missing file refuses, the module never fetches) and the funding units check, then
records `buy_the_breakers` through `apex/validation/holdout.open_once` in `reports/buy_the_breakers_holdout_opened.txt` **before** the
holdout is read. A second opening is refused. **Consequence, stated now:** once read for the inverse, 141's holdout is not clean for any
other variant of the shock cross-section (HL_EDGE 12: "a holdout read for one signal is not clean for variants of it").

## Causality proof (GROUND_TRUTH 6.5)

`prefix_sha256` over every event's hour, coins and weights up to a cut hour. On the real holdout panel the run permutes every coin's
closes after the cut (keeping which hours have bars, which is the registered universe rule's presence test) and recomputes: the hashes of
all events whose prices end before the cut must be identical, or the run refuses. Unit tests check the same on synthetic panels, and that
the weights are exactly `-1 x` 141's.

## What a pass would and would not justify

A holdout pass justifies a forward paper record on Hyperliquid's perps of the same coins on the live hourly feed (`data/live_hl`) from the
first shock after it is switched on, verdict at 20 forward events. The forward recorder is not built in this PR. Nothing here sends an
order or changes a live book. **A fail closes the shock cross-section family:** both signs have then been read; no other threshold, cut,
hold, delay or venue is tried on these dates.

## Weak points known now

- Few events (141's sweep counted about 29 in this holdout), clustered in crash weeks; t is optimistic.
- Binance bars, Hyperliquid costs; slippage in the hour after a crash is likely above the flat model, which double cost only partly covers.
- The long leg buys the coins that fell most: those include coins that keep falling toward delisting; the lab panel holds no delisted coin.
- The thirds and the 12-hour hold were 141's choices, made for the other sign.

## One cluster, one trial

`REGISTRY_TRIALS` is 320 at this writing; it goes up by one when the main agent merges this draft.

## Build notes (2026-11-29, written with the code, before any holdout return was read; clarifications only)

- **Causality proof twice (clarification).** On 141's development panel (seen) with the cut at the middle of development, **before** the
  holdout is opened: a failure refuses and the holdout stays locked. Again on the holdout panel after it is opened, cut at its middle; a
  failure there gives no verdict.
- **Holdout panel (clarification, 141's rule).** `data/lab/build` and `data/lab/y2026` joined per coin, the period ending at their last
  bar. A coin needs a first bar 30 days before the shock, so a shock in the first 30 days of 2024 has no universe and is skipped and
  counted, as 141's rule reads. BTC's hourly closes (`data/hourly/hours`) end where that file ends, which bounds the last shock hour.
- **Controls (clarification).** Control 1's coins come from 141's own permutation draw under this file's seed, then the sign is flipped;
  control 2 draws its calm hours by 141's rule and books the inverse at them.

## Results

Appended after the run, below this line, with the time of the run. Nothing above this line is edited after the run.
