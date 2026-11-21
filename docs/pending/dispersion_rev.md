# Registration: `dispersion_rev`, a one-day cross-sectional reversal on Binance perps taken only on unusually dispersed days (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21, before any run of this rule. From the idea generator's queue (`return_spread_rev`, state/ideas/20261121T010414Z_tandem.json, lens
market_structure_shape), tightened here. Code: `apex/dispersion_rev.py` (`python -m apex.dispersion_rev run [--open-holdout]`); tests
`tests/test_dispersion_rev.py` (synthetic data only).

## What it tests

Whether the 30 most liquid Binance perps' worst performers of a day outperform its best performers the next day, on the days when that day's returns are
unusually dispersed.

## Mechanism and counterparty

Short-term reversal is the return to supplying liquidity: whoever takes the other side of a day's extreme buying or selling is paid when the pressure
relaxes, and the pay is largest when liquidity is scarce and dispersion high (Nagel 2012, "Evaporating Liquidity"). The counterparty is the trader who chased
or dumped the day's extreme mover and pays the move back.

## What was done before (why this is new, and why a fail is expected)

`weekly_reversal` (53, 7-day, every Monday) failed at -0.95; `hl_reversal` (99) failed; 7-day reversal was one input of `alpha_pool` (85). All are
unconditional and weekly. `alt_weekend` (83, Sunday-to-Monday reversal on the 50 largest) beat a random signal but lost to cost (-0.25). No study conditioned a
one-day reversal on dispersion. The `alt_weekend` result says cost is the likely killer; the test is cheap and clean.

## The rule (every number a constant in the module)

- **Data:** `data/universe` (Binance USD-M daily close, quote volume, funding sum, delisted coins included) by `broad.load_universe`. A bar is labelled by its
  open; day t's close is the price at 00:00 UTC of t+1.
- **Universe:** `broad.eligible(P, Q, 30)`: the 30 most liquid by 30-day median quote volume known the day before, with 60 days of prices. (The idea's 7-day
  volume is replaced by the repo's standard list.)
- **Return:** r_t = ln(P_t / P_{t-1}). **Dispersion:** D_t = cross-sectional standard deviation of r_t, with at least 20 coins.
- **Trigger:** D_t > **1.5** x the mean of D over t-30..t-1 (at least 20 defined; t itself excluded).
- **Position:** at a trigger day's close, long the **3** lowest r_t and short the 3 highest (ties by column order), inverse 30-day volatility through t-1,
  scaled so summed |w| x daily vol = `broad.RISK_UNIT`; held for day t+1 only; flat on other days. A coin with no price on t+1 is not entered
  (`hl_multi.weights`' hindsight rule for delistings, as every book on this record).
- **Accounting:** `hl_multi._net`'s (taker 5 bp plus 2, 5 or 10 bp of slippage by liquidity rank on every change of weight; funding as paid on t+1), with the
  slippage table computed once (held equal to `_net` in the tests; the first entry's cost, which `_net`'s start leaves out, is kept here).
- **One day late:** the same weights a day later. **Double cost:** costs x 2.

## The controls

1. **Random picks:** on the same trigger days, 3 long and 3 short drawn at random from the same candidates, same sizing; **30 draws**, seed 20261128. Mean
   at or below zero (the repo's placebo).
2. **Random days:** the rule itself on as many days drawn at random from the period's non-trigger days with a defined D; **100 draws**, seed 20261129. The
   rule must beat its **95th percentile**, so the dispersion condition, which is the idea, has to matter.

## The bar, on development (2022-03-01 to 2024-12-31, `hl_multi`'s dates; every input cut at 2024-12-31)

All of: Sharpe (365, every day of the period, flat days zero) above **0.75**; one day late above zero; double cost above zero; random-picks mean at or below
zero; above the random-days 95th percentile; the block-bootstrap 95th-percentile drawdown under **25 %** (`PORTFOLIO_GATES`) with the book put at 10 % annual
volatility by **one constant** fixed on development (no vol targeting, as cluster 81 said of event books); at least **30** trigger days and **100** trades.
DSR is reported at `apex/trials.py`'s count read at run time.

## The holdout

2025-01-01 to 2026-09-30, never read for this question (these dates were seen by other rules on this record, among them 7-day reversal inside `alpha_pool`).
Opened **once** by `python -m apex.dispersion_rev run --open-holdout`: refused unless development passed, refused a second time, recorded in
`reports/dispersion_rev_holdout_opened.txt` before it is read, kept in `reports/dispersion_rev_holdout.json`. The replay starts in 2021-12 so every
feature is warm; it is scored on the holdout dates, with development's volatility constant. It survives on the same bar with Sharpe above **0.5**.

## What a pass would and would not justify

A forward paper book, nothing more. Binance futures are not an execution venue here, so trading it would also need a check on this venue's coins and the
owner's go. Nothing here changes a live file, signal, weight or limit.

## Weak points known now

- Daily closes: the reversal is measured close to close at 00:00 UTC; a bounce in the last print is not removed (the late check partly shows it).
- A one-day hold pays a full round trip per trigger day on 6 legs; the rule lives or dies on cost.
- The delisting mask reads whether tomorrow has a price (hindsight, as the rest of this record).
- Trigger days cluster in crashes; holdout and development may hold different numbers of them.

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/universe/*.parquet` (close, qvol, funding per Binance perp; what `broad.load_universe` reads; ends 2026-09).
