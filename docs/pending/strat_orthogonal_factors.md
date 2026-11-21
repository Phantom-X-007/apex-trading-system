# DRAFT registration: `orthogonal_factors` — BTC/ETH-Orthogonal Residual Momentum + Idiosyncratic Low-Vol

Status: **DRAFT registration only. Not merged into `docs/HL_EDGE.md`, trial count unchanged (310), not run on real data.**

## Mechanism & Counterparty
- Rescues near-miss retired clusters `hl_trend100` (C142: 0.48 vs 0.50 holdout), `hl_resid_mom` (C101), and `hl_low_vol` (C99) after fixing the `2026-04-03` volume seam, stripping out hidden BTC/ETH directional beta via exact causal 2-factor rolling OLS (`beta_window = 60`, lagged beta -> out-of-sample residuals), and adding cost-control overlays (`7-tranche glide`, `apply_no_trade_band(0.0025)`, `absorption_ratio_gate`).
- Cross-sectional 50/50 z-score blend of 28-day Residual Momentum Information Ratio (`RMOM`) and 30-day Idiosyncratic Low-Vol (`ILV`), dollar-neutral top/bottom thirds, inverse-vol weighted, 5% pilot per-coin cap, `|net| <= 0.25` / `|net_alts| <= 0.25`.
- Designed both standalone and as the primary low-correlation netting partner for `funding_persistence` in `portfolio_blender`.

## Rules, Controls & Pass Bar
- Engine: `apex/strategies/orthogonal_factors.py`.
- Split: development `2023-06-13..2025-06-30`; holdout `2025-07-01..2026-09-30` (on corrected `seam_scale` loader, opened once via `HoldoutGuard` only after development passes).
- Costs: 4.5 bp taker + 2/6 bp tiered slippage + hourly-summed funding + 100 bp causal delist penalty.
- Dev pass bar: net Sharpe >= 0.75, Newey-West lag-7 t >= 2.0, positive at double cost (`cost_mult=2.0`) and 1-day late (`signal_lag=1`), beats 200 cross-sectional shuffled-signal controls by >= 2 sd, and reduces blended portfolio max drawdown / raises Sharpe when netted with `funding_persistence`.
- One cluster, one trial when registered.
