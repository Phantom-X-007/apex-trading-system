# Registration: `peak_skip`, exit_learn's failed `exit_peak` model as an entry filter (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-20, before any run of this rule. Drafted as idea 2 of docs/pending/autopsy_new.md; the owner said build it. Code: `apex/peak_skip.py`, tests
`tests/test_peak_skip.py` (synthetic data only). `apex/exit_learn.py` gained `walk_models`, `feature_matrix` and `candidates`, factored out of `meta_cut` so
this reads the same fitted models; `meta_cut`'s cuts are bit-identical to before (checked on synthetic panels, all three sleeves, both model kinds).

## What it tests

Whether the top that `exit_peak` sees (cluster 280: out-of-sample AUC 0.61 to 0.62) is worth acting on where acting costs nothing. 280 failed because closing a leg
at the top and coming back at the next rebalance cost more than the give-back avoided. Here nothing held is ever closed: at a rebalance, a leg the sleeve would newly
open is not opened when the model says the top is about here.

## The rule

- **Books:** the same as 277 to 280: `apex.broad.sleeves`' `xs_carry` and `xs_mom` (weekly, Mondays) and `ts_trend` (daily) on the Binance perp universe
  (`leg_exits.load`, which is `cross_venue.panel("binance")`), broad's costs (5 bp taker plus rank slippage) and funding, via `leg_exits._net`.
- **The model:** `exit_learn`'s `exit_peak`, untouched: features `exit_learn.episode_features` (FEATURES, each known at that day's close), label "at most 0.5 sigma
  more gain in this episode's next 30 days", HistGradientBoosting (200 rounds, rate 0.05, 15 leaves, 100 rows a leaf, L2 1.0, random_state 0), refitted every
  1 January and 1 July that has two years of data behind it, on every labelled row before the refit less a 30-day embargo (`exit_learn.walk_models(..., "peak")`).
- **An entry:** the first held day of an episode in the sleeve's own weights (`days == 1` in `episode_features`), with every feature known.
- **The skip:** an entry inside a model's period is skipped when that model's probability on it is at or above the **90th percentile of the probabilities the same
  model gives the entries of its own training window** (every entry dated before the refit less the 30-day embargo). Tightened from the draft's "top decile of its own
  training window": the model is taught on legs already 1 sigma or more in profit, so its probability at a fresh entry is an extrapolation, and on synthetic data the
  decile of the rows it was taught on was never reached by `xs_carry`'s entries (zero skips). Entries are therefore compared with entries. Written before any real run.
- **A skipped leg** is flat until the sleeve's next rebalance that still holds it (the next Monday for the weekly sleeves, a change of sign for trend), and its
  weight goes to no other leg: `exit_learn._apply_cut`, the handling 277 to 280 gave a closed leg. Nothing held is closed.

## The control

The same number of skips in the scored period, drawn at random among the entries a model judged in that period, through the same `_apply_cut`. **20 draws**, seed
20261121.

## The bar, on development (2022-06-01 to 2024-12-31)

277's, in **every** sleeve: the daily difference against the sleeve held as it is has a mean above zero with t of **2.0** or more; the rule's Sharpe is at least the
random-skip mean plus two of its sd; and at double cost the difference's mean is still above zero. The draft's bar is kept as stated. (Clusters 279 and 280 raised t to
2.7 and 3.0 because they searched 8 and 12 exits jointly; this is one entry rule, one trial. The main agent may raise it; it is never lowered.)

## The holdout

2025-01-01 to 2026-09-30, never opened for 277 to 280. Opened **once** by `python -m apex.peak_skip run --open-holdout`, refused unless all three sleeves passed
development; the opening is recorded in `reports/peak_skip_holdout_opened.txt`. It survives on the same bar in every sleeve on the holdout dates. A pass changes no
stack: it becomes a registration for the stacks' own entries and the owner's decision.

## Weak points known now

- A model exists only from the first refit with two years of data behind it, so on development the filter acts only after that (the report lists each period's first
  day, threshold, entries and skips).
- A skip costs a weekly sleeve one week and a trend leg its whole sign episode, so the trend sleeve is affected far more per skip.
- The model was found to see tops on these dates (280's development), so development is not new to the model, only to this use of it.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes up by one when merged.

## Data on the PC

`data/universe/*.parquet` (close, qvol, funding per Binance perp; what `cross_venue.panel("binance")` reads). scikit-learn and numba, already used by
`exit_learn` and `leg_exits`.
