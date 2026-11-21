# DRAFT registration: `shock_cross_section`, after a BTC shock hour, long the alts that held and short the ones that broke, for 12 hours (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21 from the idea triage (docs/IDEA_TRIAGE.md, family `shock_cross_section`; source idea `shock_resilience`).
**Nothing is built and nothing has been run.** No shock hour has been counted and no return after one has been read.
Code, when built: `apex/shock_cross.py`, tests `tests/test_shock_cross.py` (synthetic data only).

## What it tests

Whether, in the hours after BTC falls sharply, alts that fell least keep beating alts that fell most.

## Why it is new, and what was done before

- **C243 `lead_lag`** (ESTATE_LEDGER task 26): BTC leads alts by about an hour; real before cost, negative after. That is a timing
  trade on the lag, not a cross-section.
- **C244 `cascade_fade`** and MASTER_PLAN's `cascade_fade` (-1.68): fading liquidation cascades fails; "cascades CONTINUE".
- **C82 `capitulation`**: long BTC and ETH after the market's large falls; -0.07.

No test has ranked coins by how they behaved in the shock and held the spread after it. The reasoning in the idea: a coin that held
in a BTC shock hour had less leverage to be liquidated; a coin that broke had more, and its liquidations are not finished. The sign
follows the cascade evidence (continuation) and is fixed here. **The opposite (buy the breakers) is not tried.**

## The rule

- **Shock hour.** An hour bar h whose BTCUSDT log return, close of h over close of h-1, is at or below log(1 - 0.025). Known at the
  close of h. A later shock within 24 hours of an event's shock hour is not a new event.
- **Universe at h.** The coins of the `data/lab` panel for that period other than BTC, with a bar at h and at every hour of the hold,
  and at least 30 days of bars before h. At least 8 coins, or the event is skipped and counted.
- **Rank.** Each coin's return over bar h (the shock hour). The idea's fixed cuts (above -0.5 %, below -5 %) are replaced, before any
  data is read, by thirds: long the top third, short the bottom third. Fixed cuts would make the legs' size depend on the event and
  often leave one empty.
- **Weights.** Within each leg, inverse 30-day volatility of hourly returns to the close of h, each leg at 0.5 of capital, so the
  book is dollar-neutral at 1x gross. Beta to BTC is reported, not hedged.
- **Entry and exit.** Entry at the close of bar h+1 (one full hour after the shock is known, as the idea's "T+1h"), exit at the close
  of h+13: 12 hours.
- **Costs.** Hyperliquid's: taker 4.5 bp plus 2 bp slippage on the ten largest by trailing volume and 6 bp otherwise, each side, on
  every leg (`hl_edge` constants). Funding: each coin's Binance settlements inside the hold from `data/funding_raw` (which starts 2023-01), charged as paid; before 2023 the day's sum in `data/universe`, pro-rated by hours held, the same way on every book and control.
- **One bar late.** Entry at the close of h+2 and exit at the close of h+14.

## Before any return is read

`python -m apex.shock_cross count` prints shock hours by period and the median universe size, reading BTC's bars and the coins'
presence only. **If development has fewer than 30 events the test stops** and records "too few". The count is written to
`reports/shock_cross_count.txt` first.

A build check comes before that: `data/lab`'s writer and bar label are not established (GROUND_TRUTH s8). For one coin and one month
the lab bars must match Binance's archive 1-hour klines as open-labelled bars, close to close within 1e-9, or the run refuses.

## The controls

1. **Random legs.** The same events, the same leg sizes, coins assigned to the long and short legs at random from that event's
   universe. 200 draws, seed 20261125, drawn from (seed, draw, event) alone.
2. **No shock.** The same rank-and-hold rule at hours where BTC's absolute hourly return is under 1 %, drawn at random from the same
   months, as many as there are events. 200 draws, same seed rule. This asks whether the ranking pays without the shock.

## The bar, on development (2020-01-01 to 2023-12-31, `data/lab/test`, 14 coins)

All of:
1. at least 30 events;
2. mean net per event above zero with t of 2 or more over events;
3. above control 1's mean plus 2 sd, and above control 2's mean;
4. above zero one bar late;
5. above zero at double cost;
6. maximum drawdown of the event book (1x gross per event, compounded in event order) under 10 %, and the block-bootstrap
   95th-percentile drawdown of its daily record, scaled to 10 % annual volatility, under 25 % (`PORTFOLIO_GATES`).

## The holdout (2024-01-01 to the end of `data/lab/y2026`, `data/lab/build` and `y2026`, opened once)

Opened only after development passed, by `python -m apex.shock_cross run --open-holdout`, which writes `shock_cross <time>` to
`reports/shock_cross_holdout_opened.txt` before reading it and refuses a second opening. Judged on conditions 2 to 6 with no minimum
count. **Which dates are clean:** `data/lab` was read by the strategy lab (clusters 224 to 228) and its 2026 runs for other rules; no
return after a BTC shock hour has been computed on any of it for this question.

## Deflated Sharpe

Computed at `REGISTRY_TRIALS` read at run time (302 at this writing; this draft adds one) with `hl_edge.FIRM_VAR_SR`, and recorded
with the count used. A book that trades a few dozen times a year will not reach the 0.90 gate; stated now, so a holdout pass earns
only paper.

## What a pass would and would not justify

- **A holdout pass** justifies a forward paper record on Hyperliquid's perps of the same coins, on the live hourly feed
  (`data/live_hl`), from the first shock after it is switched on, verdict at 20 forward events. It is also the only evidence that
  would justify asking whether it hedges `stack_core` on crash days; that is a further registration.
- **Nothing here** changes a live book or sends an order.
- **A fail** leaves C243 and C244 standing. No other threshold, rank cut, hold, entry delay or sign is tried.

## Weak points known now

- **The mechanism is a story.** After the shock hour, nobody named is forced to trade; the rule bets that leverage still to be
  cleared is in the coins that broke.
- **Few, clustered events.** Shock hours bunch in crash weeks (one event per 24 hours limits overlap, not dependence), so t is
  optimistic.
- **Different coin lists by period** (14 coins to 2023, 31 from 2024). The rule is the same; the universe is what the files hold,
  delisted coins absent, which favours the long leg.
- **Binance bars, Hyperliquid costs.** Prices are Binance's; slippage in a crash hour is likely above the flat assumption, which the
  double-cost check only partly covers.

## One cluster

One cluster, one trial. Trial count 302 at this writing (`apex/trials.py`); it goes up by one when merged.

## Data on the PC

- `data/lab/test`, `data/lab/build`, `data/lab/y2026` (Binance 1-hour bars; `strat_lab.load`), with the build check above.
- `data/hourly/hours/` BTCUSDT 1-hour closes (the shock).
- `data/funding_raw/` (settlement-level funding) and `data/universe/` (volume ranks for the slippage tier).
