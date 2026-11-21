# DRAFT registration: `shock_cross_section`, after a BTC shock hour, long the alts that held and short the ones that broke, for 12 hours (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21 from the idea triage (docs/IDEA_TRIAGE.md, family `shock_cross_section`; source idea `shock_resilience`).
**Built 2026-11-21 (`apex/shock_cross.py`, tests `tests/test_shock_cross.py`, synthetic data only); nothing has been run on data.** No
shock hour has been counted and no return after one has been read. The build fixed no rule, date or bar; where the text below left a
choice open, the build's reading is under "Build notes" at the end, each marked as a clarification or a tightening.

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

## Build notes (2026-11-21; clarifications and tightenings only, before any data was read)

Commands: `python -m apex.shock_cross count`, then `python -m apex.shock_cross run [--open-holdout]`.

- **The build check (clarification of "one coin and one month").** For each data/lab folder a period reads (development: `test`;
  holdout: `build` and `y2026`), BTC (else the folder's first coin) in the first calendar month the file covers whole, against Binance's
  archive 1-hour klines for BTCUSDT (fetched once on first run into `data/shock_cross/archive`, network). Pass: at least 90 % of the
  month's hours in both, and every common close within 1e-9 relative. The comparison with the lab shifted an hour is reported too, so a
  close-labelled file is named as such. A failure (or a failed download) refuses before anything is counted; on the holdout, before the
  opening is recorded.
- **Universe (tightening).** Bars at every hour h-1 to h+14: h-1 for the rank's return, h+14 so the one-bar-late check trades the same
  coins. "30 days of bars before h" is a first bar at or before h - 30 days. The 30-day volatility is the std of the 720 hourly log
  returns ending with bar h, with at least 480 of them; a coin without one is not in the universe.
- **Cooldown (clarification).** A shock h' with h' - h <= 24 h after the last event h is not an event; a return across a missing hour is
  no return.
- **Slippage tier (clarification).** "The ten largest by trailing volume" is `hl_edge.universe` (30-day mean quote volume) over every
  Binance perp in data/universe, on the last complete UTC day before the entry. A coin with no volume record pays the 6 bp tier.
- **Funding (clarification and tightening).** Per hour bar held (bars h+2 to h+13): inside the span `data/funding_raw` covers for the
  coin, its settlements in (entry, exit]; outside it, the day's sum in data/universe / 24. A leg with neither is charged nothing and
  counted; more than 2 % such legs in a period and the run refuses before any return. The repo's `perp_universe.fetch_all` defaults to
  2022-01, so data/universe may not cover 2020-21 on the PC; if so this refusal fires and the registration must name another source
  (for example `bayes_v2.funding`, which other lab studies use for 2020-23) before any return is read.
- **Control 1 (clarification).** Coins assigned by a permutation drawn from (seed, 1, draw, the event hour); leg sizes as the rule's
  (n // 3 each); weights inverse volatility, 0.5 a leg, as the rule.
- **Control 2 (tightening).** One hour per event per draw from the event's calendar month, drawn from (seed, 2, draw, the event hour):
  |BTC return| < 1 %, not within 24 h after any shock hour (a calm hour just after a crash is not "no shock"), and with a full universe
  (at least 8 coins). The control's figure is each draw's mean net per event.
- **Daily record (clarification).** Each event's hourly marks are booked on the UTC day of the bar they were earned in, half its cost on
  the first held bar's day and half on the exit bar's, funding on its bar's day. One constant scale to 10 % volatility, from development,
  is used for the holdout too.
- **Holdout data (clarification).** `data/lab/build` and `data/lab/y2026` joined per coin; the period ends at their last bar.
- **Count (clarification).** `count` prints both periods (the holdout from its folders' presence and BTC's bars only); `run` counts
  development only, before any return.
- **Beta (clarification).** Reported as the slope of the events' gross return on BTC's log return over the same hold.
- **Trial count.** `REGISTRY_TRIALS` is 308 at the build; the run reads it when it runs.

## Amendment 2026-11-21: a funding fallback for 2020-23 (made after the count and the refusal, before any return was read)

**What happened.** On the PC, `python -m apex.shock_cross count` gave development 142 events (2020: 36, 2021: 51, 2022: 40, 2023: 15),
median universe 13, and holdout 29 events, median universe 30, with 0 of 800 holdout legs lacking funding. `python -m apex.shock_cross run`
then refused, as the build notes foresaw: 1,095 of 1,806 development legs had no funding record in data/funding_raw (from 2023-01) or
data/universe (from 2022-01 on the PC). No return was read. This amendment was written after that count and that refusal and before any
return after a shock hour was computed.

**The amendment.** The registered sources stay first and unchanged: data/funding_raw inside the span it covers, else data/universe's day
sum / 24. Only an hour bar that both leave empty takes `bayes_v2.funding(coin)`'s settlements, in (entry, exit] as the registered record is
charged. That is the source the repo already uses for 2020-23 hourly work on these same 14 `data/lab/test` coins: `data/funding_early/<COIN>.parquet`
(Binance's public fundingRate archive, fetched for cluster 231's 2020-23 bayes_band replay, ESTATE_LEDGER cluster 231; also read by
clusters 241, 244 and the rebalance_clock and vol_band_matched registrations) and `data/funding/binance_<COIN>USDT*.parquet`. Its
convention is the registered one: a rate per settlement as published, a long pays rate x notional when positive (bayes_v2.funding's
docstring; data/funding.py). The count now reports how many legs use the fallback (`legs_using_bayes_v2_funding`). A leg with no source
at all is still charged nothing and counted, and more than 2 % such legs still refuses.

**The units check, fixed before it was run.** Where the fallback and a registered source both have a whole UTC day for a coin, the
fallback's settlements summed by day (the 00:00 settlement in the day it opens) are compared with data/universe's day sum, and separately
with data/funding_raw's settlements summed the same way, over every lab coin of the period. Pass, against each source that overlaps: at
least 95 % of the coin-days agree within 1e-6 (0.0001 % of notional a day), the summed rates agree within 1 % (ratio 0.99 to 1.01), and
there are at least 60 overlapping coin-days in all. A percent-scaled source (ratio 100), a flipped sign (ratio -1) or too short an overlap
fails. The run prints the check before the count. If any leg of the period would use the fallback and the check fails, the run refuses
before any return is read. On the holdout it refuses before the opening is recorded. The two sources overlap over 2022-23 for these coins
on the PC (data/universe from 2022-01, data/funding_raw from 2023-01).

**Unchanged.** The rule, the dates, the controls, the bar and the holdout. The holdout's funding is unaffected: none of its legs lacked a
registered record.
