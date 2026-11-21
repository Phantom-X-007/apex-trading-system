# Registration: `xyz_mom`, the inverse of `xyz_reversal` on its never-opened holdout (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-20, before any run of this rule. Drafted as idea 4 of docs/pending/autopsy_new.md; the owner said build it. Code: `apex/xyz_mom.py`, tests
`tests/test_xyz_mom.py` (synthetic data only).

## What it tests

Whether five-day momentum, rather than reversal, holds among `xyz` single stocks. Cluster 111 (`xyz_reversal`) lost Sharpe -2.24 on development against a
random-signal control of -1.28, about one control spread worse than chance, and its registration did not rule out the opposite.

## The rule

`hl_angles.rev_weights` with its signal's sign reversed through its own `sig` argument: long the best five-day log return and short the worst (top and bottom
third, `hl_edge.balanced`), among the 30 largest `xyz` single stocks by trailing 30-day median volume (known the day before), inverse 30-day volatility, a seventh
rebalanced each weekday. Costed and sized by `hl_angles.rev_book`: 10 bp a side, funding charged on what is held, vol-targeted to 10 %. Stocks are
`hl_angles.stock_columns` of the `xyz` panel from `hl_xyz.load` (finished bars only). A day late: `rev_weights(..., delay=1)`. Double cost: 20 bp a side.

## What development is here

111's development dates (2025-10-13 to 2026-05-31) were read for the opposite sign, so **they decide nothing about this rule**. What runs on them is a build check
and nothing else: gross of cost, this book's daily return must be the negative of 111's (to 1e-9 on at least 99 % of days; ties in rank can differ). It compares
returns, never Sharpes, so no performance is read into the decision to open the holdout. `python -m apex.xyz_mom run` runs it.

## The control

111's: a random standard-normal signal through the same `rev_weights` and `rev_book`, **100 draws**, seed 20261123, scored on the holdout dates.

## The bar, on the holdout (111's never-opened holdout, 2026-06-01 to 2026-09-30)

All of: Sharpe above 0.75, a day late above zero, at double cost above zero, and above the control's mean plus 2 sd. Opened **once** by
`python -m apex.xyz_mom run --open-holdout`, refused unless the build check passed, and recorded in `reports/xyz_mom_holdout_opened.txt` before it is read (a second
opening is marked as no new evidence in its report). After that it is judged forward, on paper, from 2026-10-01; that forward scorer is not built here.

## Caution, written now

`xyz_crowd` (66), the opposite of 64, swapped sign between periods (2.68 on development, -2.65 on holdout). Four months are a short holdout, and a pass on them is
weak: it earns a forward paper run, nothing more. The `xyz` record also misses its delisted markets (HL_EDGE section 11, "Survivorship"); on a momentum book those
are likely losers that were bought, so the bias runs in the rule's favour.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/universe.json` and `data/hl/xyz/d1/*.parquet`, `data/hl/xyz/h4/*.parquet`, `data/hl/xyz/funding/*.parquet` (what `hl_xyz.load` reads; the 4-hour
bars are loaded but not used by this rule).
