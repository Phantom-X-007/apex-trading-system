# Pre-Registration & Math Spec: Master Fund Compound Strategy Fusion & Legacy-vs-Upgraded A/B Study (Wave 28-C)

**Status:** PRE-REGISTERED DRAFT (Wave 28-C, Pure Lane A — Creative Compound Strategy Lab). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) remains unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, zero `apex.live` imports).

- **Source strategies & ground truth:**
  - `docs/APEX_MASTER_STRATEGY.md` Operating Stance, Hard Line 4 (register before running; never report unmeasured numbers; never soften bars), Section 8 (Creative Couplings), Section 14B (Detective File H7), and Section 14C (Binance funding re-rank, wider ATR stops + regime throttle, weekend fade).
  - `docs/GROUND_TRUTH.md` §0 (invariants & domain boundaries), §1.1–§1.2 (Hyperliquid, Binance, and `xyz:` builder fee/funding rules), §2 (UTC timestamp conventions), §5 (research discipline, `REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`, `PORTFOLIO_GATES`), and §6 (causal integrity, execution realism, statistical scepticism).
  - Component modules evaluated in fusion: `apex/crypto_book_binance_rerank.py`, `apex/stop_throttle_study.py`, `apex/detective_funding_loops.py`, and `apex/fade_forward.py` / `apex/hl_xyz.py`.
- **Implementation target:** [`apex/master_fund_compound_study.py`](../../apex/master_fund_compound_study.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.master_fund_ab.v1"`).
- **Verification suite:** [`tests/test_wave28c_master_fund_compound_study.py`](../../tests/test_wave28c_master_fund_compound_study.py) (100% synthetic fixtures so CI passes on clean Ubuntu with zero `data/`).

> **Hard Line 4 Lock:** Committed BEFORE reading any real local market prices, funding prints, or `xyz:` bars from `data/`. Every parameter, split date, cost assumption, and `PASS`/`FAIL` threshold below is fixed prior to the single empirical run and will NOT be softened or retuned post-hoc.

---

## 0. Ground-Truth Invariants & Engineering Mandates

1. **Exact `decimal.Decimal` arithmetic (`GROUND_TRUTH.md` §0.2):** All prices, OHLC bars, funding rates, ATR(20), MA200, box-stress bps, stop triggers, gap-adjusted fills, taker+slippage fees, portfolio weights, equity paths, drawdowns, fee drags, paired return deltas, Sharpe, Calmar, `t`-stat, PSR, DSR, and CSCV PBO are computed in exact `decimal.Decimal` (50-digit working context). Pure-Decimal APIs reject raw Python `float`, `bool`, `None`, `NaN`, `sNaN`, `Inf`, non-positive prices, invalid OHLC ordering, and negative fees fail-closed.
2. **Causal integrity & `prefix_sha256` invariance (`GROUND_TRUTH.md` §6.1):** Every decision at UTC day $d$ close (or Sunday 20:00 UTC pre-entry for Study 2) uses ONLY bars whose close is $\le$ decision time and funding settlements $\le$ decision time. Mutating or truncating all prices, OHLC bars, and funding strictly after any cutoff date $T$ MUST leave `prefix_sha256` bit-for-bit identical (`hmac.compare_digest`) while altering the full-sample digest.
3. **No mid fills & realistic venue costs (`GROUND_TRUTH.md` §1.1–§1.2, §6.2):**
   - Hyperliquid perps: `4.5 bp` taker/side + tiered slippage (`2.0 bp` top-10 liquid majors: `BTC, ETH, SOL, XRP, DOGE, BNB, AVAX, LINK, ADA, SUI`; `6.0 bp` all other coins).
   - Hyperliquid protective stop-market exits: gap-adjusted fill (`min(-stop_dist, open/prev_close - 1)` for longs; `max(+stop_dist, open/prev_close - 1)` for shorts) + `4.5 bp` taker + `6.0 bp` conservative stop-market exit slippage (`10.5 bp` one-way at `1x`, `21.0 bp` at `2x`).
   - Binance USD-M perps (delta-neutral H7 hedge leg): `5.0 bp` taker/side + same tiered slippage (`2.0 bp` top-10 / `6.0 bp` others), so full 4-leg cross-venue delta-neutral turnover pays `(9.5 + 2 * slip_bp)` per unit one-way weight change (`13.5 bp` majors / `21.5 bp` others at `1x`; `27.0 bp` / `43.0 bp` at `2x`).
   - Hyperliquid `xyz:` builder markets (`hl_xyz.py`): `0.9 bp` taker/side for `growthMode == "enabled"` markets (`9.0 bp` standard fee stress), plus volume-ranked slippage (`1.0 bp` top 10, `3.0 bp` rank 11–30, `8.0 bp` rest), charged at `2 * fee + 3 * slip` round-trip (`2x` slippage entering Sunday thin weekend book, `1x` exiting Monday open).
   - **Stress suite:** All three studies are evaluated at both **`1x`** and **`2x`** total transaction cost multipliers; Study 1 also evaluates **`1-day-late`** Binance signal lag; Study 2 also evaluates **`standard_fee = True`** (`9.0 bp` everywhere).
4. **Funding sign convention (`GROUND_TRUTH.md` §1.1):** Positive funding rate $F > 0$ means longs pay $w \cdot F$ and shorts receive. Positions decided at day $d$ close earn day $d+1$ price return and pay/receive day $d+1$ funding strictly over $(d+1\text{d}, d+2\text{d}]$.
5. **Viewer safety (`AGENTS.md` Zero-Trust):** Output schema `apex.master_fund_ab.v1` exposes zero local filesystem paths, zero `0x` wallet addresses, zero secrets, and strict RFC-8259 JSON (`allow_nan=False`) sealed with deterministic `snapshot_sha256`.

---

## 1. Fixed Development vs Out-of-Sample Split Dates

All split dates are anchored to existing APEX study boundaries (`stop_throttle_study.py`, `hl_xyz.py`) before reading any real data:

| Study | Warmup | Development (In-Sample) | Out-of-Sample (OOS) | Full Evaluation Span |
|---|---|---|---|---|
| **Study 1** (Fused Carry × Regime Throttle × H7) | Pre-`2024-02-01` (BTC from `2023-06-01` for causal MA200/ATR20) | `2024-02-01 .. 2025-11-10` (649 days) | `2025-11-11 .. 2026-09-30` (324 days) | `2024-02-01 .. 2026-09-30` (973 days) |
| **Study 2** (Filtered `xyz:` Weekend Fade Overlay) | Trailing 30d Friday median USD vol & std | `2025-10-13 .. 2026-06-30` | `>= 2026-07-01` (latest complete weekend in local `data/hl/xyz/`) | `2025-10-13 .. latest` |
| **Study 3** (Legacy vs Upgraded Master Fund Meta-Portfolio) | Inherited from Studies 1 & 2 | `2024-02-01 .. 2025-11-10` (649 days) | `2025-11-11 .. 2026-09-30` (324 days — **all sleeves live simultaneously!**) | `2024-02-01 .. 2026-09-30` (973 days) |

> **Prior-exposure disclosure (honesty):** Per `apex/fade_forward.py`, `weekend_fade` previously inspected `xyz:` dates `2025-10-13 .. 2026-11-06`, and `stop_throttle_study.py` opened `2025-11-11 .. 2026-09-30` once on 2026-11-29. We therefore report Dev, OOS, and Full candidly without claiming virgin untouched data where prior studies read overlapping calendars; fresh post-`2026-11-29` weekends (if any exist in local `data/hl/xyz/`) are flagged separately.

---

## 2. Study 1 — Fused Carry × Regime Throttle × H7 Basis Sleeve vs Legacy Crypto Book

### 2.1 Universe & Data Alignment
- Exact overlapping Hyperliquid / Binance coin universe from `data/funding/hyperliquid_<COIN>.parquet` and `data/funding/binance_<COIN>USDT*.parquet` paired with Hyperliquid daily OHLC bars (`data/hl/d1/<COIN>.parquet`) and Binance daily closes (`data/universe_ohlcv/<COIN>USDT.parquet` or `data/universe/<COIN>USDT.parquet` for cross-venue basis realization on H7 legs and pre-2024-01-01 BTC MA200 warmup).
- Strict fair eligibility (`require_both_sources = True`): a coin is eligible on a rebalance day iff it has valid finite HL OHLC, trailing 30d vol (`min_vol_days = 15`), valid 7d HL funding (`min_signal_days = 5`), AND valid 7d Binance funding (`min_signal_days = 5`). Minimum eligible cross-section `MIN_ELIGIBLE_COINS = 6`.

### 2.2 Fixed Parameters & Arms Compared Side-by-Side
- **Carry portfolio constructor (`crypto_book_binance_rerank.py`):**
  - `lookback_days = 7`, `min_signal_days = 5`, `vol_lookback_days = 30`, `min_vol_days = 15`, `quantile = 1/3`, `rebalance_weekday = 0` (Monday UTC).
  - `target_gross = 1.00`, `max_gross = 2.00`, `max_coin_weight = 0.20`, `max_dollar_net = 0.05`, `max_alt_net = 0.05`.
- **Legacy Arm (`LEGACY_HL_CARRY_DD25_STOP10`):**
  - Carry ranked on **Hyperliquid 7d funding** (`rank_source = "hl"`).
  - Continuous drawdown throttle (`LEGACY_DD`: $m_t = \max(0, 1 - \text{dd}_{t-1} / 0.25)$).
  - Flat `10%` (`0.10`) exchange stop (`FLAT_PCT`).
  - H7 overlay: OFF (`0%`).
- **Upgraded Fused Arm (`UPGRADED_FUSED_CARRY_REGIME_H7`):**
  - Carry ranked on **Binance 7d funding** (`rank_source = "binance"`, evaluated at `signal_lag_days = 0` and stressed at `signal_lag_days = 1`).
  - **Regime-only throttle (`REGIME_GATE`):**
    - $m_t = 1.00$ when `BTC_close[d] >= BTC_MA200[d]` AND `box_stress_bp[d] < 100`.
    - $m_t = 0.50$ when EITHER `BTC_close[d] < BTC_MA200[d]` OR `box_stress_bp[d] >= 100` (or missing stress -> fail closed).
    - $m_t = 0.25$ when BOTH hold OR `box_stress_bp[d] >= 130`.
    - `box_stress_bp[d]` uses the strictly causal BTC stress proxy (`35 bp` baseline + `1300 * max(0, dd7 - 0.10)` + `4 * max(0, rv20_ann_pct - 80)` from `stop_throttle_study.py`).
  - **Protective stop:** Causal `4.0x ATR(20)` stop (`clamp(4.0 * ATR(20)/close, 0.05, 0.60)`, fallback `0.20` during warmup).
  - **Delta-Neutral `H7` Extreme-Funding Convergence Overlay:**
    - Evaluated daily at close of day $d$ across coins having BOTH HL close & funding and Binance close & funding on day $d$.
    - Cross-venue daily funding divergence: $s^{\text{div}}_{i,d} = F^{\text{HL}}_{i,d} - F^{\text{BN}}_{i,d}$.
    - **Cap-pin accelerating guard (`detective_funding_loops.py`):** If the final HL hourly funding settlement of day $d$ satisfies $|r^{\text{HL}}_{\text{last}}| \ge 0.0045$ (`90%` of HL's `0.50%/h` native cap) AND $|r^{\text{HL}}_{\text{last}}| \ge |r^{\text{HL}}_{\text{prev}}|$, DO NOT enter (`WAIT_FOR_CAP_RELEASE`).
    - **Entry trigger:** Not currently held in H7 AND not blocked by cap-pin guard AND EITHER:
      - $|s^{\text{div}}_{i,d}| \ge 0.0012$ (`12 bp/day` = `43.8%/yr` cross-venue funding dislocation), OR
      - Day-$d$ peak HL hourly funding $\max |r^{\text{HL}}| \ge 0.0005$ (`5 bp/h` = `438%/yr`) with $|s^{\text{div}}_{i,d}| \ge 0.0005$ and $\operatorname{sign}(s^{\text{div}}_{i,d}) = \operatorname{sign}(F^{\text{HL}}_{i,d})$.
      - Direction on HL perp: $d_{\text{HL}} = -\operatorname{sign}(s^{\text{div}}_{i,d})$; simultaneous equal-and-opposite hedge $-d_{\text{HL}}$ on Binance USD-M perp (strictly delta-neutral: net coin exposure = `0`).
    - **Hold / Exit hysteresis (prevents round-trip fee churn):** Hold open H7 leg while $\operatorname{sign}(s^{\text{div}}_{i,d}) = -d_{\text{HL}}$, $|s^{\text{div}}_{i,d}| \ge 0.0003$ (`3 bp/day`), and `hold_days < 7` (`H7_MAX_HOLD_DAYS = 7`); exit cleanly once spread converges below `3 bp/day`, flips sign, reaches `7` days, or loses valid price on either venue.
    - **Sizing:** `H7_PER_COIN_WEIGHT = 0.05` (5% per active pair, scaled by regime throttle $m_t$), capped at `H7_MAX_GROSS = 0.25` (25% per side; `0%` when no extreme dislocation exists).
    - **Realized daily H7 PnL on day $t = d+1$:**
      $$R^{\text{H7}}_t = \sum_i w^{\text{H7}}_{i,d} \cdot \left(r^{\text{HL}}_{i,t} - r^{\text{BN}}_{i,t}\right) - \sum_i w^{\text{H7}}_{i,d} \cdot \left(F^{\text{HL}}_{i,t} - F^{\text{BN}}_{i,t}\right) - \sum_i \left|w^{\text{H7}}_{i,d} - w^{\text{H7}}_{i,d-1}\right| \cdot \frac{(9.5 + 2 \cdot \text{slip}_i) \cdot \text{cost\_mult}}{10{,}000}.$$
    - **Combined Upgraded Crypto Sleeve daily return:** `R_carry_throttled(t) + R_H7(t)` (with total combined gross audited and reported).
- **Ablations also reported transparently:**
  1. `LEGACY_HL_CARRY_DD25_STOP10`
  2. `ABLATION_BN_CARRY_LEGACY_RISK` (Binance rank + Legacy DD/25% + 10% stop)
  3. `ABLATION_BN_CARRY_ATR4X_REGIME` (Binance rank + 4x ATR(20) + BTC-MA200/Box regime throttle, NO H7)
  4. `ABLATION_H7_BASIS_SOLO` (Standalone delta-neutral H7 basis sleeve)
  5. `UPGRADED_FUSED_CARRY_REGIME_H7` (Full compound fusion)

### 2.3 Study 1 Unsoftened Pass Bars
- `s1_bar_1_beats_legacy_sharpe_1x_and_2x`: Upgraded beats Legacy on Sharpe at both `1x` and `2x` cost on BOTH Full and OOS.
- `s1_bar_2_paired_t_ge_2_0`: Paired daily return delta (`Upgraded - Legacy`, Full `1x`) Student $t \ge 2.00$.
- `s1_bar_3_oos_sharpe_ge_0_50`: Upgraded OOS (`1x`) Sharpe $\ge 0.50$.
- `s1_bar_4_2x_cost_and_1d_late_positive`: Upgraded Full Sharpe $> 0$ at `2x` cost AND at `1-day-late` Binance lag.
- `s1_bar_5_stop_fires_cut_ge_75pct`: Stop fires reduced $\ge 75\%$ vs Legacy on Full span.
- `s1_bar_6_causality`: `prefix_sha256` causality invariant == `True`.

---

## 3. Study 2 — Filtered Weekend Fade Overlay (`weekend_fade` × Causal Vol/Cascade/Funding Stress Filter)

### 3.1 Baseline Unfiltered `weekend_fade` (`UNFILTERED_WEEKEND_FADE`)
- Exact `hl_xyz.py` arithmetic in pure `decimal.Decimal` over `xyz:` 4h bars (`data/hl/xyz/`):
  - Sunday $s$ stamps: `ref = s - 28h` (Fri 20:00 UTC open / Sat 00:00 UTC close), `entry = s + 16h` (Sun 16:00 UTC open / Sun 20:00 UTC close), `exit = s + 24h` (Mon 00:00 UTC open / Mon 04:00 UTC close), `fri = s - 2d`.
  - Eligible on Friday: 30d median USD volume (`min_periods=10`) $\ge \$1{,}000{,}000$, 30d daily log-return std (`min_periods=10`) $> 0$, `|ln(C[entry]/C[ref])| >= 0.01`.
  - Side $= -\operatorname{sign}(m_i)$, inverse-vol weights summing to `1.0`, cost $= (2 \cdot \text{fee}_i + 3 \cdot \text{slip}_i) \cdot 10^{-4} \cdot \text{cost\_mult}$, funding summed strictly over `(Sun 20:00 UTC, Mon 04:00 UTC]`.

### 3.2 Strictly Causal Pre-Entry Stress Filter (`FILTERED_WEEKEND_FADE`)
Every filter input closes at or before **Sunday 20:00 UTC** (`entry + 4h`):
1. **Leg-level Vol Outlier Gate:** Drop leg $i$ if $|m_i| / \sigma_{30, i, \text{fri}} \ge 4.0$ ($\ge 4\sigma$ macro regime break rather than routine weekend drift).
2. **Leg-level Cascade Acceleration Gate:** Let $m^{\text{late}}_i = \ln(C[\text{Sun }16{:}00\text{ open}, i] / C[\text{Sun }08{:}00\text{ open}, i])$ (last 8 hours into Sunday 20:00 UTC close). Drop leg $i$ if $|m_i| \ge 0.04$ AND $\operatorname{sign}(m^{\text{late}}_i) = \operatorname{sign}(m_i)$ AND $|m^{\text{late}}_i| / |m_i| \ge 0.60$ (momentum accelerating into entry).
3. **Leg-level Pre-Entry Funding Stress Gate:** Using hourly `xyz:` funding settlements strictly in `(Sat 00:00 UTC, Sun 20:00 UTC]`, drop leg $i$ if $\max_{\text{last 4h}} |f_{i,h}| \ge 0.0005$ (`5 bp/h` extreme dislocation) OR $\text{side}_i \cdot f_{i,\text{last}} \ge 0.0002$ (fade leg would pay $\ge 2\text{ bp/h}$ adverse funding).
4. **Book-level Macro Shock & Vol-Regime Throttle (risk reduction only, scale $\in \{0, 0.5, 1.0\}$):**
   - **Broad one-sided shock (`scale = 0.00`, skip weekend):** Triggered if $\ge 5$ raw legs qualified (`|m_i| >= 0.01`), $\ge 85\%$ moved in the same direction, AND median $|m_i| \ge 0.025$ (`2.5%`).
   - **Vol-regime spike (`scale = 0.50`, half size):** Triggered if median cross-sectional ratio $\sigma_{5,\text{fri}} / \sigma_{30,\text{fri}} \ge 1.75$ across eligible `xyz:` markets (requiring $\ge 3$ names with valid 5d and 30d vol).
   - **Calm (`scale = 1.00`):** Full fade size across surviving legs (re-normalized by `1 / vol_i`).

### 3.3 Study 2 Unsoftened Pass Bars
- `s2_bar_1_improves_calmar`: Filtered Full Calmar > Unfiltered Full Calmar.
- `s2_bar_2_improves_worst_weekend`: Filtered Worst Weekend return > Unfiltered Worst Weekend return.
- `s2_bar_3_improves_max_dd`: Filtered MaxDD < Unfiltered MaxDD.
- `s2_bar_4_oos_sharpe_ge_0_50`: Filtered OOS (`>= 2026-07-01`) Sharpe $\ge 0.50$.
- `s2_bar_5_2x_cost_positive`: Filtered Full (`2x` cost) Sharpe $> 0$.
- `s2_bar_6_causality`: `prefix_sha256` causality invariant == `True`.

---

## 4. Study 3 — Master Fund Legacy-vs-Upgraded Meta-Portfolio A/B (`apex.master_fund_ab.v1`)

### 4.1 Portfolio Construction & Conservation
Anchored to `hl_xyz.py` Cluster 67 (`CORE_SHARE = 0.75`):
- `W_CRYPTO = Decimal("0.75")`, `W_FADE = Decimal("0.25")`, strictly conserving `W_CRYPTO + W_FADE == Decimal("1.00")`.
- **Legacy APEX Stack:** `0.75 * LEGACY_HL_CARRY_DD25_STOP10 + 0.25 * UNFILTERED_WEEKEND_FADE`.
- **Upgraded Master Fund:** `0.75 * UPGRADED_FUSED_CARRY_REGIME_H7 + 0.25 * FILTERED_WEEKEND_FADE`.
- On dates before `xyz:` markets listed (`< 2025-10-13`), the 25% fade reserve earns `0%` symmetrically in both portfolios. On the OOS window (`2025-11-11 .. 2026-09-30`, 324 days), ALL sleeves run simultaneously on real local data.

### 4.2 Overfitting & Multiple-Testing Controls
- **Firm-wide DSR (`GROUND_TRUTH.md` §5):** Imports `REGISTRY_TRIALS` (`320`) directly from `apex.trials` with `FIRM_SR_SD = 0.91`, reporting exact PSR and DSR (non-normal skew/kurtosis adjusted).
- **CSCV PBO (Bailey, Borwein, López de Prado, Zhu 2015):** Evaluated over $N = 8$ pre-defined structural portfolio configurations (`legacy_stack`, `legacy_crypto_only`, `bn_carry_legacy_risk_unfiltered_fade`, `bn_carry_atr4x_regime_unfiltered_fade`, `bn_carry_atr4x_regime_filtered_fade`, `upgraded_fused_unfiltered_fade`, `upgraded_master_fund`, `upgraded_crypto_only`) across $S = 16$ contiguous blocks ($\binom{16}{8} = 12{,}870$ IS/OOS splits; dynamically reduced to even $S \in \{4, 8, 12\}$ only for tiny synthetic test panels).

### 4.3 Master Fund Meta-Portfolio Unsoftened Pass Bars (10 Bars)
1. `bar_1_dev_sharpe_ge_0_75`: Upgraded Master Fund Dev (`1x`) Sharpe $\ge 0.75$.
2. `bar_2_oos_sharpe_ge_0_50`: Upgraded Master Fund OOS (`1x`) Sharpe $\ge 0.50$.
3. `bar_3_2x_cost_positive`: Upgraded Master Fund OOS (`2x`) Sharpe $> 0$ AND Full (`2x`) Sharpe $> 0$.
4. `bar_4_1d_late_positive`: Upgraded Crypto Sleeve (`1-day-late` Binance lag, Full `1x`) Sharpe $> 0$.
5. `bar_5_beats_legacy_paired_t`: Paired daily delta (`Upgraded - Legacy`, Full `1x`) $t$-stat $\ge 2.00$ AND OOS Sharpe delta $> 0$.
6. `bar_6_max_dd_lt_25pct`: Upgraded Full MaxDD $< 25.0\%$ AND OOS MaxDD $< 25.0\%$.
7. `bar_7_stop_churn_reduction_ge_75pct`: Upgraded stop fires cut $\ge 75\%$ vs Legacy on Full span.
8. `bar_8_cscv_pbo_lt_0_50`: CSCV PBO $< 0.50$.
9. `bar_9_dsr_ge_0_90`: Firm-wide DSR (`REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`) $\ge 0.90$ (unsoftened; reported candidly).
10. `bar_10_causality_prefix_sha256`: All `prefix_sha256` proofs (Studies 1, 2, 3) == `True`.

**Overall Meta-Verdict:** `PASS` iff **all 10/10** bars pass; otherwise `FAIL` (with exact `bars_passed / 10` and unvarnished diagnostics). Passing or failing changes ZERO live parameters; any live change requires a dedicated `lane-b` PR and explicit owner approval.

---

## 5. Proposed Trial Count Impact (Pending Owner Merge)

- Proposed new trials upon owner merge into `docs/HL_EDGE.md`: `3` (Study 1 compound fusion, Study 2 filtered weekend fade overlay, Study 3 meta-portfolio A/B). Authoritative `apex/trials.py:REGISTRY_TRIALS = 320` is untouched in this Lane A branch.

---

## 6. Empirical Real-Data Results (`2026-11-30`, Single Run — Zero Retuning)

Executed ONCE after pre-registration commit `22c24197` via:
```powershell
python -X specialize=0 -m apex.master_fund_compound_study --run-local-data --data-dir C:\Users\User\apex-trading-system\data
```

- **Schema:** `apex.master_fund_ab.v1` | **Mode:** `PAPER_SHADOW_ONLY` (`LIVE_ORDER_CAPABLE = False`, `viewer_safe = True`)
- **Authoritative DSR trial count:** `REGISTRY_TRIALS = 320` (`FIRM_SR_SD = 0.91`)
- **Deterministic digest:** `snapshot_sha256 = 3498def1a0a19e639e48b5148797c6a77c8a6618e1ce7b1d1bbf1ad017181f29`
- **Causality `prefix_sha256` invariance proofs:** `all_causal_invariant = True`
  - Study 1 (cut `2025-06-01`): `prefix_identical = True`, `full_changed = True`, hash `7810cbc08a1a1a06...`
  - Study 2 (cut `2026-05-10`, mutating cutoff Sunday's own Monday exit bar): `prefix_identical = True`, `full_changed = True`, hash `7bf12509be7689f3...`
  - Study 3 Meta-Portfolio (cut `2025-06-01`): `prefix_identical = True`, `full_changed = True`, hash `b19b9714d0476749...`

---

### 6.1 Study 1 — Fused Carry × Regime Throttle × H7 Basis Sleeve vs Legacy Crypto Book

- **Universe:** 30 overlapping Hyperliquid / Binance coins (`AAVE, ADA, APT, ARB, ATOM, AVAX, BCH, BNB, BTC, DOGE, DOT, ENA, ETH, FIL, HYPE, INJ, LINK, LTC, NEAR, ONDO, OP, SEI, SOL, SUI, TIA, TON, TRX, UNI, WIF, XRP`), executed on Hyperliquid daily OHLC + hourly-summed HL funding (with Binance daily closes for exact cross-venue H7 basis realization and pre-2024-01-01 BTC daily closes for causal MA200 warmup).
- **Spans:** Dev `2024-02-01..2025-11-10` (649d), OOS `2025-11-11..2026-09-30` (324d), Full `2024-02-01..2026-09-30` (973d).

| Arm | Full Sharpe | Full CAGR | Full Calmar | Full MaxDD | Full Stops | Bind% | Fee Drag (bps) | Dev Sharpe | OOS Sharpe | OOS MaxDD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `LEGACY_HL_CARRY_DD25_STOP10_1X` | `-1.3209` | `-7.91%` | `-0.3607` | `21.94%` | `1,097` | `99.18%` | `672.90` | `-1.2500` | `-1.9381` | `6.04%` |
| `LEGACY_HL_CARRY_DD25_STOP10_2X` | `-1.6748` | `-8.70%` | `-0.3736` | `23.29%` | `1,097` | `99.28%` | `1,080.68` | `-1.7288` | `-2.3285` | `4.44%` |
| `ABLATION_BN_CARRY_LEGACY_RISK_1X` | `-0.0348` | `-1.04%` | `-0.0849` | `12.27%` | `1,030` | `98.97%` | `1,410.72` | `-0.0880` | `+0.0783` | `6.27%` |
| **`ABLATION_BN_CARRY_ATR4X_REGIME_1X`** *(no H7)* | **`+0.6145`** | **`+6.86%`** | **`+0.5190`** | `13.21%` | **`53`** | `41.32%` | `1,115.12` | **`+0.7734`** | **`+0.1489`** | `6.64%` |
| `ABLATION_BN_CARRY_ATR4X_REGIME_2X` *(no H7)* | `+0.2637` | `+2.47%` | `+0.1550` | `15.96%` | `53` | `41.32%` | `2,230.26` | `+0.4101` | `-0.1936` | `6.94%` |
| `ABLATION_H7_BASIS_SOLO_1X` *(506 entries, 0 cap-pin blocks)* | `-2.8909` | `-0.73%` | `-0.2996` | `2.43%` | `0` | `0.00%` | `714.32` | `-2.5982` | `-4.4902` | `0.61%` |
| `ABLATION_H7_BASIS_SOLO_2X` | `-8.1092` | `-3.35%` | `-0.3858` | `8.69%` | `0` | `0.00%` | `1,428.63` | `-9.1588` | `-6.1550` | `1.27%` |
| **`UPGRADED_FUSED_CARRY_REGIME_H7_1X`** | **`+0.5522`** | **`+6.08%`** | **`+0.4542`** | `13.38%` | **`53`** | `41.32%` | `1,829.44` | `+0.7158` | `+0.0652` | `6.73%` |
| `UPGRADED_FUSED_CARRY_REGIME_H7_2X` | `-0.0207` | `-0.96%` | `-0.0520` | `18.55%` | `53` | `41.32%` | `3,658.89` | `+0.0843` | `-0.3687` | `7.23%` |
| `UPGRADED_FUSED_CARRY_REGIME_H7_1D_LATE_1X` | `-0.0140` | `-0.90%` | `-0.0395` | `22.89%` | `54` | `41.32%` | `1,809.88` | `-0.0804` | `+0.2026` | `7.54%` |

- **Paired Daily Return Delta (`Upgraded - Legacy`):**
  - Full `1x`: **`+1,467.08 bp/yr`** (Spread Sharpe `+1.4393`, **`t = +2.3500`**, daily win rate `55.09%`), Stop Fires cut **`95.17%`** (`1,097 -> 53`).
  - Dev `1x`: `+1,851.55 bp/yr` (`t = +2.1724`); OOS `1x`: `+696.93 bp/yr` (`t = +0.8997`).
  - Full `2x`: `+870.77 bp/yr` (`t = +1.3762`); OOS `2x`: `+175.83 bp/yr` (`t = +0.2197`).
- **Study 1 Pre-Registered Verdict: `FAIL` (`4/6` bars passed):**
  - `PASS`: `s1_bar_1_beats_legacy_sharpe_1x_and_2x`, `s1_bar_2_paired_t_ge_2_0` (`+2.3500`), `s1_bar_5_stop_fires_cut_ge_75pct` (`95.17%`), `s1_bar_6_causality` (`True`).
  - `FAIL`: `s1_bar_3_oos_sharpe_ge_0_50` (`+0.0652` in BTC-bear OOS where regime throttle bound `86.73%`), `s1_bar_4_2x_cost_and_1d_late_positive` (Full `2x` `-0.0207`, `1d-late` `-0.0140`).
- **Honest Ablation Takeaway:**
  - Switching to Binance funding **alone** under legacy risk (`ABLATION_BN_CARRY_LEGACY_RISK`) still stalls at Sharpe `-0.0348` because legacy 10% stops fire `1,030` times and the DD/25% throttle binds `98.97%` of days.
  - Pairing **Binance Carry + 4x ATR(20) + Regime Throttle** (`ABLATION_BN_CARRY_ATR4X_REGIME`) unlocks the true compound jump: Dev Sharpe **`+0.7734`**, Full Sharpe **`+0.6145`**, Full `2x` cost Sharpe **`+0.2637`**, cutting stop fires `95.17%`.
  - Adding the **daily cross-venue taker H7 overlay** (`ABLATION_H7_BASIS_SOLO`) **hurt** performance (`-2.8909` solo Sharpe, `714.32 bps` of 4-leg cross-venue taker+slippage drag across 506 entries at `1x`), pulling the fused sleeve's Dev Sharpe from `+0.7734` down to `+0.7158` and Full `2x` Sharpe from `+0.2637` down to `-0.0207`. Daily taker cross-venue basis arbitrage on 12 bp/day spreads does not clear 4-leg taker+slippage costs (`27–43 bp` RT); any future H7 trial must be maker-only and restricted to extreme hard-cap dislocations.

---

### 6.2 Study 2 — Filtered Weekend Fade Overlay (`xyz:` 4h Bars)

- **Universe:** 125 `xyz:` builder markets (178 total markets across `xyz/io/para` for Friday volume ranking), **58 complete weekends** (`2025-10-20 .. 2026-11-23`; Dev `37` weekends `2025-10-20..2026-06-29`, OOS `21` weekends `2026-07-06..2026-11-23`, `0` complete weekends post-`2026-11-29`). Prior exposure `2025-10-13..2026-11-06` disclosed per `apex/fade_forward.py`.
- **Causal Filter Actions:** Skipped `3` macro-shock weekends, half-sized `1` vol-regime weekend, dropped `6` cascade-accelerating legs, dropped `31` funding-stress legs, dropped `0` vol-outlier legs (`657` legs traded vs `782` unfiltered).

| Book | Full Sharpe | Full CAGR | Full Calmar | Full MaxDD | Worst Wknd | Traded/All | Fee Drag (bps) | Dev Sharpe | OOS Sharpe | OOS Calmar | OOS Worst |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`UNFILTERED_WEEKEND_FADE_1X`** | **`+2.3833`** | **`+26.84%`** | **`6.6197`** | **`4.05%`** | **`-2.66%`** | `46/58` | `719.47` | `+1.7641` | **`+3.3046`** | **`20.9818`** | **`-1.75%`** |
| `FILTERED_WEEKEND_FADE_1X` | `+2.3583` | `+25.91%` | `6.3978` | `4.05%` | `-2.66%` | `43/58` | `661.61` | `+1.8767` | `+3.1042` | `13.7531` | `-2.13%` |
| `UNFILTERED_WEEKEND_FADE_2X` | `+1.7870` | `+18.81%` | `3.8452` | `4.89%` | `-2.74%` | `46/58` | `1,438.94` | `+1.2374` | `+2.5895` | `11.3007` | `-1.97%` |
| `FILTERED_WEEKEND_FADE_2X` | `+1.7998` | `+18.57%` | `3.8588` | `4.81%` | `-2.74%` | `43/58` | `1,323.21` | `+1.4150` | `+2.3906` | `7.8320` | `-2.35%` |
| `UNFILTERED_WEEKEND_FADE_STD_FEE` *(9 bp)* | `+1.8420` | `+19.41%` | `4.0294` | `4.82%` | `-2.81%` | `46/58` | `1,383.71` | `+1.2252` | `+2.7373` | `12.9389` | `-1.88%` |
| `FILTERED_WEEKEND_FADE_STD_FEE` *(9 bp)* | `+1.8528` | `+19.08%` | `3.9999` | `4.77%` | `-2.81%` | `43/58` | `1,275.93` | `+1.4009` | `+2.5384` | `8.8378` | `-2.26%` |

- **Paired Weekend Delta (`Filtered - Unfiltered`, `1x`):** Full `-1.42 bp/wknd` (`-73.92 bp/yr`, `t = -0.5884`); OOS `-7.00 bp/wknd` (`-363.82 bp/yr`, `t = -1.3672`).
- **Study 2 Pre-Registered Verdict: `FAIL` (`3/6` bars passed):**
  - `PASS`: `s2_bar_4_oos_sharpe_ge_0_50` (`+3.1042`), `s2_bar_5_2x_cost_positive` (`+1.7998`), `s2_bar_6_causality` (`True`).
  - `FAIL`: `s2_bar_1_improves_calmar` (`6.3978` vs `6.6197`), `s2_bar_2_improves_worst_weekend` (`-2.66%` vs `-2.66%`), `s2_bar_3_improves_max_dd` (`4.05%` vs `4.05%`).
- **Honest Takeaway:** Filtering mildly helped during the Dev period (`+1.8767` vs `+1.7641`) and slightly trimmed fee drag (`-57.9 bps`), **but failed to improve Full Calmar, MaxDD, or Worst Weekend, and hurt OOS performance (`+3.10` vs `+3.30`)** because large synchronized `xyz:` weekend moves mean-reverted profitably at Monday open. Keep `weekend_fade` unfiltered — it already exhibits tight drawdown (`4.05%`), survives `2x` costs (`+1.79` Sharpe) and `9.0 bp` standard fees (`+1.84` Sharpe), and needs no discretionary stress gate.

---

### 6.3 Study 3 — Legacy APEX Stack vs Upgraded Master Fund Meta-Portfolio (`75%` Crypto / `25%` Fade)

| Portfolio (`75% Crypto / 25% Fade`) | Window | Cost | Sharpe | CAGR | Calmar | MaxDD | Worst Day | Stops | Bind% | Fee Drag (bps) | PSR | DSR (`N=320`) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `LEGACY_APEX_STACK` | Full (973d) | `1x` | `-0.8260` | `-4.01%` | `-0.2674` | `14.98%` | `-2.27%` | `1,097` | `99.18%` | `653.26` | `0.0878` | `0.0000` |
| `LEGACY_APEX_STACK` | Dev (649d) | `1x` | `-1.2500` | `-6.57%` | `-0.4549` | `14.43%` | `-2.27%` | `830` | `98.77%` | `404.46` | `0.0464` | `0.0000` |
| `LEGACY_APEX_STACK` | OOS (324d) | `1x` | `+0.3901` | `+1.34%` | `+0.4900` | `2.73%` | `-0.93%` | `267` | `100.00%` | `248.81` | `0.6444` | `0.0159` |
| `LEGACY_APEX_STACK` | Full / OOS | `2x` | `-1.2191` / `+0.3586` | `-5.13%` / `+0.99%` | `-0.3049` / `+0.3903` | `16.84%` / `2.53%` | `-2.26%` / `-0.77%` | `1,097` / `267` | `99.28%` / `100%` | `1,107.68` / `418.90` | `0.0210` / `0.6338` | `0.0000` / `0.0143` |
| **`UPGRADED_MASTER_FUND`** | **Full (973d)** | **`1x`** | **`+0.7808`** | **`+6.92%`** | **`+0.6848`** | **`10.10%`** | `-2.85%` | **`53`** | `41.32%` | `1,506.71` | **`0.9003`** | `0.0010` |
| **`UPGRADED_MASTER_FUND`** | **Dev (649d)** | **`1x`** | **`+0.7158`** | **`+6.96%`** | **`+0.6890`** | **`10.10%`** | `-2.85%` | **`33`** | `18.64%` | `1,134.72` | `0.8324` | `0.0045` |
| **`UPGRADED_MASTER_FUND`** | **OOS (324d)** | **`1x`** | **`+1.0317`** | **`+6.83%`** | **`+1.4625`** | **`4.67%`** | `-2.01%` | **`20`** | `86.73%` | `372.00` | `0.8273` | `0.0690` |
| **`UPGRADED_MASTER_FUND`** | **Full / OOS** | **`2x`** | **`+0.1619` / `+0.4124`** | `+1.07%` / `+2.53%` | `+0.0754` / `+0.5147` | `14.15%` / `4.92%` | `-2.89%` / `-2.02%` | `53` / `20` | `41.32%` / `86.73%` | `3,013.43` / `743.99` | `0.6044` / `0.6493` | `0.0000` / `0.0186` |
| `DIAG_UPGRADED_CRYPTO_UNF_FADE` | Full / OOS | `1x` | `+0.7728` / `+0.9979` | `+6.84%` / `+6.61%` | `+0.6773` / `+1.3578` | `10.10%` / `4.87%` | `-2.85%` / `-2.01%` | `53` / `20` | `41.32%` / `86.73%` | `1,520.67` / `385.95` | `0.8980` / `0.8196` | `0.0010` / `0.0647` |

- **Paired Meta-Portfolio A/B Delta (`Upgraded Master Fund - Legacy APEX Stack`):**
  - **Full `1x`:** Sharpe **`+1.6068`** (`-0.8260 -> +0.7808`), CAGR **`+10.93%`** (`-4.01% -> +6.92%`), Calmar **`+0.9522`**, MaxDD **`-4.88 pp`** (`14.98% -> 10.10%`), Paired Daily Spread **`+1,107.36 bp/yr`** (Sharpe `+1.4476`, **`t = +2.3636`**, win rate `55.09%`), Stop Fires cut **`95.17%`** (`1,097 -> 53`).
  - **Dev `1x`:** Sharpe **`+1.9658`**, CAGR `+13.53%`, Paired Spread `+1,388.67 bp/yr` (`t = +2.1724`).
  - **OOS `1x` (all sleeves live simultaneously):** Sharpe **`+0.6416`** (`+0.3901 -> +1.0317`), CAGR **`+5.49%`**, Calmar **`+0.9725`**, Paired Spread `+543.89 bp/yr` (`t = +0.9326`, win rate `56.48%`).
  - **Double Cost (`2x`):** Full Sharpe delta **`+1.3810`** (`-1.2191 -> +0.1619`, `+665.55 bp/yr`, `t = +1.4015`); OOS Sharpe delta **`+0.0538`** (`+0.3586 -> +0.4124`, `+169.34 bp/yr`).
- **CSCV PBO (8 structural configurations, $S = 16$, $12{,}870$ IS/OOS splits):**
  - Full `1x`: **`PBO = 0.1173`** (`lambda_median = +2.0794`, `p_oos_loss = 0.1580`) — strong OOS rank preservation across configurations.
  - OOS `1x`: **`PBO = 0.4711`** (`lambda_median = +0.2231`, `p_oos_loss = 0.2835`).

#### Unsoftened Pre-Registered Master Fund Bars (10 Bars)

| # | Pre-Registered Bar | Threshold | Measured | Result |
|---:|---|---|---|---|
| 1 | `bar_1_dev_sharpe_ge_0_75` | Dev `1x` Sharpe `>= 0.75` | `+0.7158` | **`FAIL`** |
| 2 | `bar_2_oos_sharpe_ge_0_50` | OOS `1x` Sharpe `>= 0.50` | `+1.0317` | **`PASS`** |
| 3 | `bar_3_2x_cost_positive` | Full & OOS `2x` Sharpe `> 0` | `+0.1619` / `+0.4124` | **`PASS`** |
| 4 | `bar_4_1d_late_positive` | Crypto `1d-late` Full Sharpe `> 0` | `-0.0140` *(OOS `+0.2026`)* | **`FAIL`** |
| 5 | `bar_5_beats_legacy_paired_t` | Full `1x` paired `t >= 2.00` & OOS dSR `> 0` | `t = +2.3636`, OOS dSR `+0.6416` | **`PASS`** |
| 6 | `bar_6_max_dd_lt_25pct` | Full & OOS MaxDD `< 25.0%` | `10.10%` / `4.67%` | **`PASS`** |
| 7 | `bar_7_stop_churn_reduction_ge_75pct` | Stop fires cut `>= 75.0%` | `95.17%` (`1,097 -> 53`) | **`PASS`** |
| 8 | `bar_8_cscv_pbo_lt_0_50` | Full CSCV PBO `< 0.50` | `0.1173` *(OOS `0.4711`)* | **`PASS`** |
| 9 | `bar_9_dsr_ge_0_90` | Firm DSR (`N=320, sd=0.91`) `>= 0.90` | `0.0010` *(OOS `0.0690`)* | **`FAIL`** |
| 10 | `bar_10_causality_prefix_sha256` | All 3 `prefix_sha256` proofs `True` | `True` (3/3) | **`PASS`** |

**HONEST OVERALL VERDICT: `FAIL` (`7/10` bars passed) | `ab_superiority_confirmed = True`**

**Synthesis & Next Pre-Registered Action (Zero Live Edits Here):**
1. **Compound Winner Confirmed Over Legacy:** Even while carrying H7's taker fee drag, the Upgraded Master Fund decisively outperformed the Legacy APEX Stack across EVERY cost level and window (`+1.6068` Full Sharpe delta, `t = +2.3636`, `+10.93%` CAGR, `-4.88 pp` MaxDD, `-95.17%` stop fires, `CSCV PBO = 0.1173`, `OOS Sharpe = +1.0317`, positive at `2x` cost).
2. **Exact Failure Attribution (Saved Capital via Hard Line 4):**
   - **Drop daily taker H7 cross-venue overlay** (`-2.89` solo Sharpe, `-714 bps` 4-leg taker drag) — removing it alone lifts the crypto carry/regime sleeve's Dev Sharpe from `+0.7158` to `+0.7734` and Full `2x` Sharpe from `-0.0207` to `+0.2637`.
   - **Keep `weekend_fade` unfiltered** (`+2.38` Full / `+3.30` OOS Sharpe, `4.05%` MaxDD) — the pre-entry stress filter did not improve tail risk or Calmar across the 58-weekend `xyz:` record.
   - **Same-day Binance funding delivery is mandatory** (`1-day-late` crypto sleeve dropped to `-0.0140` Full Sharpe), confirming the Section 14C #1 priority for a same-day server feed.
   - **Firm-wide DSR (`N = 320`):** Any single-sleeve or meta-portfolio below annualized Sharpe `~2.65` fails `DSR(320) >= 0.90`; reported candidly alongside `PSR = 0.9003` and `CSCV PBO = 0.1173`.
3. Any promotion of Binance-ranked carry, `4x ATR(20)` stops, or the BTC-MA200/Box regime throttle into live runners (`apex/live/*`) requires a separate dedicated `lane-b` PR and explicit owner approval.

