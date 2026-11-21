# DRAFT registration: `funding_persistence` — Funding Information Ratio (FIR) Beta-Neutral Carry

Status: **DRAFT registration only. Not merged into `docs/HL_EDGE.md`, trial count unchanged (310), not run on real data.**

## Mechanism & Counterparty
- Standard carry (`HL_EDGE` 43–45, 119, 132) ranks coins by raw 7-day funding sum `F_7d`, conflating fleeting 1-day squeeze spikes (which mean-revert and squeeze shorts) with persistent structural retail leverage.
- `funding_persistence` ranks by the causal Funding Information Ratio `FIR = (mean(F_7d) / (std(F_7d) + 5e-5)) * |mean(sign(F_7d))|`, weights by inverse 30-day price vol clipped at the mainnet pilot's 5% per-coin cap, neutralizes rolling 30-day BTC beta (`max_btc_hedge = 0.25`), enforces `|net| <= 0.25` and `|net_alts| <= 0.25`, and glides across 7 weekday tranches.
- Counterparty: persistent directional leverage payers on Binance/Hyperliquid.
- Live parity: same-day `BinPerp` funding read from Hyperliquid `predictedFundings` (210 coins verified live 2026-11-21), eliminating the 1-day Binance archive lag.

## Rules, Controls & Pass Bar
- Engine: `apex/strategies/funding_persistence.py` (pure functions; `live_target_row` shares `build_weights` identically).
- Split: development `2024-02-01..2025-11-30` (the exact regime where live Monday carry failed in `cap_study`); holdout `2025-12-01..2026-09-30` opened once via `HoldoutGuard` only after development passes.
- Costs: 4.5 bp taker + 2/6 bp tiered slippage + 100 bp causal delist penalty; must pass net Sharpe >= 0.75 in dev, remain > 0 at double cost (`cost_mult=2.0`) and 1-day late (`signal_lag=1`), beat 200 cross-sectional shuffled-funding controls by >= 2 sd, and beat raw `F_7d` Monday carry at the same 5% cap.
- Holdout bar: Sharpe >= 0.50, max DD < 10%, DSR at firm `REGISTRY_TRIALS` reported alongside Newey-West lag-7 paired t vs baseline carry.
- One cluster, one trial when registered.
