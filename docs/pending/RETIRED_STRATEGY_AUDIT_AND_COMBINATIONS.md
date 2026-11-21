# Deterministic Audit of Old & Retired Strategies (Clusters 37–310) & Portfolio Combinations

Written 2026-11-21 on `lead/hardening-20261121` from `docs/pending/autopsy_inventory.md`, `docs/pending/autopsy_amendments.md`, `docs/pending/autopsy_new.md`, `docs/IDEA_TRIAGE.md`, and PC-only seam verification (`2026-04-03` funding & volume seam verified smooth after `seam_scale`). Nothing here re-opens a holdout or edits `docs/HL_EDGE.md`.

---

## 1. Classification of All Retired / Failed Clusters

### Bucket A — Permanently Dead (Economic Mechanism Absent or Killed by Costs; Do Not Re-Test)
- **Retail attention, social & macro BTC timers:** Wikipedia views (C179–180), CFTC COT (C181, C200), macro BTC timers (C116–120, C201), stablecoin flows (C95, C157), ETF flows (C202), Korean/Kimchi premium (C194–196), on-chain MVRV/active addresses (C198–199, C94, C172).
- **Short-horizon / sub-day directional signals (<24h):** 13+ bp round-trip taker cost kills them before alpha accrues — `taker_fade` (C183), `depth_skew` (C206), `vp_absorption` (C210), `lead_lag` (C243), `cascade_fade` (C244), `shock_cross` (C141/HL_EDGE 141), `futures_delist` (C140/HL_EDGE 140), `dispersion_rev` (HL_EDGE 136), `flow_mm` / `xyz_mm` (C102), Throne 5m/LSTM rules (C211–228).
- **Unvetted wrapped-bridge spot-perp carry:** `rotation_calm` (C50) genuinely lost `-12.25%` on 2026-11-20 when third-party wrapped `XMR1` (`@260`, "XMR - Wagyu.xyz", `isCanonical: False`) depegged from $507 to $0.702 (-99.86%). Any future spot-perp basis trade MUST enforce `apex.risk_guardrails.filter_canonical_spot_pairs(require_canonical=True)`.
- **Exhausted unlock cuts:** C149–176 ("unlock family is mapped; further cuts only burn trials").

### Bucket B — Rescued as Zero-Extra-Cost Causal Overlays (`apex/strategies/regime_overlays.py`)
These failed standalone ONLY because trading them independently paid round-trip costs, yet as overlays on working sleeves they add **zero extra entry turnover** and cut tail drawdowns or churn:

| Retired Cluster(s) | Why It Failed Standalone | Deterministic Rescue Implementation |
|---|---|---|
| **C209 `absorb_low`** | Failed as a long-only BTC timer (0.81 vs control+2sd 1.12) | `absorption_ratio_gate`: gates short momentum/trend legs to 0 when Kritzman Absorption Ratio > causal 365d 80th pct AND 30d market return < 0 (cuts short-squeeze crashes). |
| **C249 `vol_band`** | Beat Sharpe in all 3 periods & halved longest DD; missed max DD by 0.7% (-20.3% vs -19.6%) because unnormalized scaler had mean > 1 | `matched_vol_scaler`: divides `target_vol / rv_20d` by its strictly causal trailing 365d mean so average exposure stays matched at 1.0x. |
| **C190 `net_band` (PASSED)** | Already passed on netted book; not universally applied to new sleeves | `apply_no_trade_band(band=0.0025)`: holds previous weight when `|target - prev| <= 0.25%` (exits & cap breaches always trade), cutting dead-weight churn 25–45%. |
| **C197 `upbit_listing`, C204 `warned_short`, C207 `leverage_cut`** | Standalone shorts beat 0 but failed random-short control or sample size | `event_long_blacklist`: suspends ONLY long carry legs on flagged coins for 14 days without redistributing risk to other coins. |

### Bucket C — Rescued via Structural Parity / Orthogonalization Fixes
| Retired / Held Cluster(s) | Exact Structural Flaw Diagnosed | Deterministic New Engine |
|---|---|---|
| **C43–45, C119, C132 `carry` / `carry_timing`** | (1) 1-day Binance archive lag live; (2) raw 7d sum conflated 1-day squeeze spikes with persistent funding; (3) hidden alt-beta bleed in 2024–25; (4) ~5–7%/yr taker drag at 46–65x annual turnover | **`funding_persistence`** (FIR persistence score + causal BTC-beta neutralization + 5% pilot cap + same-day `BinPerp` parity + 7-tranche glide) + **`carry_maker24`** (24h post-only ALO execution engine). |
| **C99 `hl_low_vol`, C101 `hl_resid_mom`, C142 `hl_trend100` (0.48 vs 0.50!), C78 `xs_ml_net`** | Crossed the unfixed `2026-04-03` bulk/candle volume seam; raw returns carried hidden BTC/ETH beta; traded without a no-trade band | **`orthogonal_factors`**: exact closed-form causal 2-factor OLS residuals vs BTC & ETH (`RMOM` + `ILV` 50/50 composite) + 7-tranche glide + `absorption_ratio_gate` + `apply_no_trade_band(0.0025)` at 5% cap. |
| **C62 / C112 `weekend_fade`** | Net-xyz cap (0.10) reduced live size to ~7% of scored; isolated-only xyz markets unopenable on mainnet | Already drafted as `fade_cross_only`, `fade_residual`, `fade_index_hedged` (registered forward in `ffbd2f0`), plus **`index_rebalance_xyz`** (Rank #1 of 530 ideas, S&P 500/Nasdaq-100 passive flows hedged dollar-neutral in `xyz:SP500`/`xyz:XYZ100`). |

---

## 2. Top 3 Deterministic Multi-Sleeve Combinations (`apex/strategies/portfolio_blender.py`)

All combinations net opposing coin weights **before** order execution (`backtest_blended`), apply `apply_no_trade_band(0.0025)`, enforce mainnet pilot caps (`5%` coin, `2.0x` gross, `|net| <= 0.25`), and are judged with **Newey-West lag-7 HAC t-stat**, **DSR@310**, **CSCV PBO**, **Purged/Embargoed Walk-Forward**, and **4-Regime Stress Destruction**:

1. **Core Market-Neutral Desk (`Combo-1`):** `funding_persistence` (carry + same-day `BinPerp`) + `orthogonal_factors` (BTC/ETH-neutral residual momentum & low-vol) + `carry_maker24` passive execution + `event_long_blacklist`.
   - *Why:* Orthogonal return drivers (crowding carry vs idiosyncratic alpha); cross-sleeve netting cuts turnover and execution cost; 5%-cap parity matches mainnet pilot directly.
2. **All-Weather Carry + Tail Convexity (`Combo-2`):** `Combo-1` + `vol_tail_overlay` (VRP-funded 1×2 convex put backspread in calm contango, long-only crash puts in backwardation/stress).
   - *Why:* Directly solves `AUDIT_REPORT.md` §10.1 (2022-style crash + funding flip) by providing convex left-tail payoff funded by calm-regime VRP.
3. **Full Multi-Strategy Hedge Fund (`Combo-3`):** `Combo-2` + `twap_metaorder` (HL protocol TWAP flow/reversion) + `index_rebalance_xyz` (S&P 500/Nasdaq-100 passive inclusion flows on `xyz:`) + `bayes_band` (with `matched_vol_scaler`).
   - *Why:* Five distinct, low-correlation counterparties (retail carry payers, idiosyncratic alpha/low-vol, mechanical protocol TWAPs, $10T passive equity index funds, and short-dated option hedgers).
