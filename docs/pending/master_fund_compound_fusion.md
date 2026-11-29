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

## 6. Empirical Real-Data Results

*(PENDING — Pre-registration committed BEFORE reading real local data from `data/`. Exact measured real-data outcomes will be appended here in a subsequent commit after running `apex/master_fund_compound_study.py --run-local-data` once.)*
