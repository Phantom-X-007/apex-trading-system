# Registration: `fade_residual`, the weekend fade on each builder market's move net of what BTC did over the same hours, judged on forward weekends (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21, before any run of this rule. Drafted as audit idea 8 (docs/pending/audit_fade_residual.md). Code: `apex/fade_residual.py` on
`apex/fade_forward.py`; tests `tests/test_fade_residual.py` (synthetic data only). Uses `hl_xyz.fade_event`'s new optional `move` argument (left out, nothing
changes; see fade_cross_only.md).

## What it tests

Whether the part of a builder market's weekend move that crypto does not explain is the part the reopen reverses. `weekend_fade` sells each `xyz` market's
whole move from Saturday 00:00 to Sunday 20:00 UTC. Part of it is common weekend risk appetite, visible in crypto, which trades all weekend; that part may be
real news the reopen keeps. Not tested before: `bn_fade` (112) and cluster 113 compared the fade with Binance's weekend prices of the same underlyings; neither
split the move into a crypto-explained part and a residual. The stale variant changes the time the move is read, not the signal.

## Mechanism and counterparty

Weekend traders in thin builder books are paid out at the reopen by the oracle snap. Removing the BTC-beta part keeps the bet on the book's own pressure,
which the oracle reverses, rather than on the weekend's macro news, which the reopen may confirm.

## Why forward only

As for `fade_cross_only`: HL_EDGE section 11 rules out further closed-session variants on the dates `weekend_fade` read (2025-10-13 to 2026-11-06), and the
weekends since were read by its forward record; the fade grid's PBO is already 0.6 (reports/stress_committee_20261121T011026Z.md). The verdict counts only
weekends from Sunday **2026-11-29** (`fade_forward.FORWARD_FROM`; move it to the first Sunday after the merge if merged after 2026-11-28).

## The rule

- **BTC:** Hyperliquid's BTC perp from the crypto book's hourly cache `data/live_hl/BTC_1h.parquet` (closed bars only, about 200 days kept, topped up every
  paper tick). BTC at a 4-hour stamp's close is the close of the hourly bar labelled stamp + 3 h.
- **Beta:** for each market c and weekend, the OLS slope of c's 4-hour log returns on BTC's over the bars stamped in (ref - 60 days, ref], each known at its
  bar's close, so the last is the bar closing at the reference price (Saturday 00:00). Only bars where both have a return, at least **120** of them (a third of
  360), else beta 0 (the market's own move, as the plain fade; the share of such legs is reported). Clipped to **[-1, 2]**.
- **Move:** `move_c = ln(C_c(info) / C_c(ref)) - beta_c x ln(BTC(info) / BTC(ref))` at `weekend_fade`'s own ref (Saturday 00:00) and info (Sunday 20:00).
- **Then `hl_xyz.fade_event` unchanged** with `move_c` as its signal: the 1 % threshold on |move_c|, inverse volatility, fees, slippage (twice on the way in),
  funding, `delist_exit`, one times capital. The legs are builder markets only; nothing in BTC is traded.
- **Weekends:** as `fade_cross_only` (four finished stamps, the newest bar 6 h past the exit), and BTC at ref and info. A weekend without BTC is left out of
  every book here, the plain fade included, so all books count the same weekends.
- **One bar late:** the move (and BTC's) read to Sunday 16:00. **Double cost:** x 2. Standard fee: reported.

## The control

The plain `weekend_fade` on the same weekends, which must be beaten; and a random side per leg through this book, **200 draws**, seed 20261126.

## The bar, on the forward weekends (fixed now)

Opened once by `python -m apex.fade_residual run --open-holdout`, with the same guard as `fade_cross_only` (26 counted weekends with 15 traded, or 52; the
build check passed; not opened before; recorded in `reports/fade_residual_holdout_opened.txt` first; kept in `reports/fade_residual_verdict.json`). All of:
1. Sharpe (365, `weekend_fade`'s scoring) above **0.5**;
2. above the **plain fade's Sharpe** on the same weekends;
3. one bar late above zero; 4. double cost above zero;
5. above the random-side control's **95th percentile**;
6. maximum drawdown within **15 %**; 7. at least 15 traded weekends.
DSR reported at the run-time trial count; not expected to clear 0.90.

## What runs before the verdict

`python -m apex.fade_residual run`: the build check, returns only, on the seen dates: (i) the loop equals `weekend_fade`; (ii) with every beta set to 0 the
residual book equals the plain fade on the weekends that have BTC (to 1e-12), so the only difference the rule makes is the beta term. Then the forward counts.
No Sharpe of this rule is computed on a seen date.

## What a pass would and would not justify

A paper book beside `weekend_fade`, scored forward; replacing the live fade's signal would be a written proposal to the owner, shipped OFF behind a flag.
Nothing here changes a live file.

## Weak points known now

- About 26 weekends; a 60-day beta of a young market is noisy, and many markets will fall back to 0 in their first two months.
- The beta is estimated on all 4-hour bars, weekend bars included, so a market's past weekend pressure is partly in its own beta.
- BTC stands for crypto risk appetite; ETH or a basket might explain more. Only BTC is registered.
- The BTC cache keeps about 200 days, so a run long after the record would need it intact.

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/*` (what `hl_xyz.load` reads) and `data/live_hl/BTC_1h.parquet` (the crypto paper book's feed).
