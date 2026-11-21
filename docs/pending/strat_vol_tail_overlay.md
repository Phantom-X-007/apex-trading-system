# DRAFT registration: `vol_tail_overlay` — VRP-Funded Carry Tail-Hedge Overlay

Status: **DRAFT registration only. Addresses `docs/IDEA_TRIAGE.md` (options blind spot) and `AUDIT_REPORT.md` §10.1 (2022-style crash). Not merged into `docs/HL_EDGE.md`, trial count unchanged (310), not run on real data.**

## Mechanism & Counterparty
- Portfolio role: cap left-tail drawdown of `stack_core` / carry books during sudden -25% to -50% crypto deleveraging crashes and funding flips without bleeding carry on calm days.
- Structure: defined-risk **1x2 convex put backspread** (short 1x 30-delta 30d put funding 2x long 10-delta 30d crash puts — NEVER naked short gamma) active ONLY during calm contango (`IV_30d - RV_30d >= 5 vol pts` AND `IV_30d > IV_7d` AND `RV_7d <= 1.5 * RV_30d`).
- Stress regime (`IV_30d <= IV_7d` or `RV_7d > 1.5 * RV_30d`): short-vol leg closes immediately; only long 10-delta crash puts remain (monetized once `|delta| >= 0.45`).
- Counterparty: retail/institutional near-dated directional put buyers paying variance risk premium in calm contango.

## Rules, Controls & Pass Bar
- Engine: `apex/strategies/vol_tail_overlay.py` (pure Black-Scholes Greeks + Deribit-realistic fee min(3 bp underlying, 12.5% premium) + 4% half-spread per side).
- Venue prerequisite: Deribit options account (or verified Deribit historical surface dataset for development `2021-01..2024-06` and single-use holdout `2024-07..2026-09`).
- Pass bar (overlay evaluation): combined `carry + overlay` reduces worst-week & max drawdown by >= 30% relative to unhedged carry across crash regimes while costing <= 1.5%/yr net drag (or positive standalone Sharpe) at realistic Deribit spreads & double cost.
- One cluster, one trial when registered.
