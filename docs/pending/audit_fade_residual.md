# DRAFT registration: `fade_residual`, the weekend fade on each builder market's move net of what crypto did over the same weekend

Status: **draft from the audit of 2026-11-21 (idea 8). One cluster when registered. Not run.**

## Why

- The weekend fade (cluster 62) sells each `xyz` market's whole move from Saturday 00:00 to Sunday 20:00 while its home exchange is shut.
- Part of that move is common weekend risk appetite, which crypto (open all weekend) also shows. That part may not snap back at the reopen:
  if crypto fell all weekend, US futures often open lower too.
- The part that does snap back is plausibly the residual: the builder book's own drift against the market.
- Not dead. `bn_fade` (112) asked whether the fade replicates on Binance, and failed (t 0.96). Cluster 113 traded Binance's own weekend
  move on `xyz` and was not added (+0.083 % without its best three weekends). Neither separated a market's move into a crypto-explained
  part and a residual. The fade's own `stale_info` variant changes the measuring time, not the signal.

## Mechanism and counterparty

Weekend traders in thin builder books are paid out at the reopen by the oracle snap. Removing the crypto-beta part of the move keeps the
bet on the pressure that the oracle reverses, rather than on the weekend's macro news.

## Data

- `data/hl/xyz/*_h4.parquet` (builder markets).
- `data/hl/d1/BTC.parquet` and `data/live_hl/BTC_1h` (BTC at the same stamps).
- All have been on the PC since 2025-10.

## The rule

- For each market c, `beta_c` is the OLS slope of its 4-hour log returns on BTC's over the 60 trading days before the Friday (`known_day`),
  using only bars when both trade. It is clipped to [-1, 2].
- `move_c = ln(C_c(info)/C_c(ref)) - beta_c * ln(BTC(info)/BTC(ref))`, at the same `ref` (Saturday 00:00) and `info` (Sunday 20:00).
- From there, `hl_xyz.fade_event` unchanged: the 1 % threshold on `|move_c|`, inverse vol, costs, funding and `delist_exit`.
- The fade trades only the builder legs. It is not hedged with BTC; that is idea 10.

## Control

- The plain weekend fade on the same weekends, which must be beaten.
- 200 random-side draws.

## Bar

**Development:** weekends before 2026-07-01 (`hl_xyz` dev).

- Sharpe above the plain fade's on the same weekends.
- Above 0.75.
- Positive at double cost and in `stale_info`.
- Above the random control's 95th percentile.

**Holdout:** 2026-07-01 to 2026-11-06, once. These dates have been read for the plain fade, so the holdout is weak evidence. Sharpe above
0.5 and above the plain fade's. Then forward.

## Weak points

- About 50 weekends.
- Betas on 60 days of a young market are noisy.
- The fade grid's PBO is already 0.6 (reports/stress_committee_20261121T011026Z.md), so variants of the fade are where overfitting has
  already been seen. A pass here must clear the holdout.
