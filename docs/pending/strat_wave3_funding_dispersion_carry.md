# Alpha Wave 3 Math Spec — Section 150 / Cluster 319: `funding_dispersion_carry`

**Status:** Pre-registered in `docs/HL_EDGE.md` Section 150 (Cluster 319; trial count raised to 320) BEFORE any execution on real `data/universe/`.

## 1. Problem & Economic Mechanism

Live-observable perpetual carry (`cap_study` HL_EDGE 119; 1-day-lagged 7-day Binance funding `shift(1)`) loses money during compressed funding regimes (mid-2023, parts of 2024–2025) because the portfolio continues paying ~25–40x/yr taker + slippage turnover (`~3%/yr` friction) to harvest a cross-sectional funding spread that has compressed near Binance's flat `+0.01%/8h` (`+10.95%/yr`) floor.

Because the cross-sectional funding dispersion between top-third and bottom-third liquid coins is **directly observable strictly before trading** (using the exact same live-observable `shift(1)` Binance funding), scaling gross exposure smoothly down to `0.0` (cash) whenever trailing annualized gross carry fails to clear `2x` the portfolio's execution-cost hurdle eliminates negative-EV churn in compressed regimes while staying `1.0x` invested during active leverage regimes.

## 2. Exact Mathematical Specification

### Clock, Units & Data Contract
- Universe: Binance USD-M daily perp archive `data/universe/*.parquet` (900 coins including delisted coins; zero survivorship bias), columns `close`, `qvol`, `funding`.
- Bar label: UTC open `t` (00:00 UTC); closes at `t + 1d`.
- Live-observable funding signal at close `t` (matching `cap_study` 119's 1-day Binance archive lag):
  $$F^{\text{obs}}_{i,t} = F_{i,\, t - 1 - L}, \qquad L = \text{signal\_lag} \in \{0\text{ (base)}, 1\text{ (1d-extra-late stress)}\}.$$
- Trailing 7-day mean observed daily funding:
  $$\bar{f}_{i,t} = \text{mean}\!\left(F^{\text{obs}}_{i,\, t-6..t}\right), \quad \text{min\_periods} = 5.$$
- Realization: weight $w_{i,t}$ decided at close `t` is held over day `t + 1` (`held = w.shift(1)`), earning price return $P_{i,t+1}/P_{i,t} - 1$ and paying/receiving **actual** day `t + 1` funding $-w_{i,t} F_{i,t+1}$ (positive `F` means longs pay, shorts receive).

### Eligible Universe & Base Lagged Carry Weights (`w_base`)
At close `t`:
1. Trailing 30-day median USD quote volume $V^{(30)}_{i,t}$ (`min_periods = 10`). Eligible set $\mathcal{E}_t$: top `50` coins by $V^{(30)}_{i,t}$ with $V^{(30)}_{i,t} \ge \$500{,}000$, finite $P_{i,t} > 0$, trailing 30-day log-return volatility $\sigma_{i,t} > 0$ (`min_periods = 10`), and finite $\bar{f}_{i,t}$.
2. Liquidity tier for slippage: top `10` by $V^{(30)}_{i,t}$ pay `2.0 bp` slippage; ranks 11–50 pay `6.0 bp` slippage (all pay `4.5 bp` HL perp taker fee).
3. Cross-sectional carry selection ($k = \lfloor |\mathcal{E}_t| / 3 \rfloor \ge 3$):
   - Short top $k$ coins by $\bar{f}_{i,t}$ (highest funding -> shorts collect funding).
   - Long bottom $k$ coins by $\bar{f}_{i,t}$ (lowest/negative funding).
   - Inverse-vol weights $1/\sigma_{i,t}$ scaled to `0.5` gross per leg (`1.0x` gross), clipped at mainnet pilot cap `max_coin = 0.05`, re-balanced to strict dollar neutrality (`pos_sum == neg_sum`) and net caps (`|net| <= 0.25`, `|net_alts| <= 0.25`).
4. 7-tranche weekday glide: average of 7 weekday-pinned schedules (eliminates single-weekday timing luck from HL_EDGE 132).

### Strictly Causal Funding-Dispersion Regime Scaler (`scale_t in [0, 1]`)
At each close `t`, over eligible coins $\mathcal{E}_t$ with finite $\bar{f}_{i,t}$:
1. Cross-sectional top-third minus bottom-third annualized portfolio gross carry yield (at `0.5` gross per leg):
   $$Y_t = 365 \cdot 0.5 \cdot \left(\text{mean}_{i \in \text{top } k}(\bar{f}_{i,t}) - \text{mean}_{i \in \text{bot } k}(\bar{f}_{i,t})\right) = 182.5 \cdot \Delta\bar{f}_t, \qquad Y_t \leftarrow \max(0, Y_t).$$
2. Causal EWMA smoothing (`span = 14`, `min_periods = 5`, `adjust = False`):
   $$\tilde{Y}_t = \text{EMA}_{14}(Y_t).$$
3. Smooth cost-hurdle linear ramp (anchored to `~3%/yr` annual friction hurdle):
   $$s_{\text{raw},t} = \text{clip}\!\left(\frac{\tilde{Y}_t - 0.06}{0.18 - 0.06},\; 0.0,\; 1.0\right).$$
   - Below `6.0%/yr` gross spread (~2× friction): `0.0` (cash).
   - Above `18.0%/yr` gross spread (~6× friction): `1.0` (full 1.0x gross).
4. Causal scalar deadband (`scale_deadband = 0.15`): update $s_t = s_{\text{raw},t}$ only when $s_{\text{raw},t} \in \{0.0, 1.0\}$ or $|s_{\text{raw},t} - s_{t-1}| > 0.15$, preventing micro-churn across all 50 coins from tiny daily spread wiggles.
5. Final target weights:
   $$w_t = \text{apply\_no\_trade\_band}\!\left(s_t \cdot w^{\text{base}}_t,\; \text{band}=0.0025,\; \text{max\_coin}=0.05\right) \cdot \mathbf{1}_{P_t > 0}.$$
- **Matched Unscaled Baseline:** identical pipeline with $s_t \equiv 1.0$ on every bar.

### Cost & Delisting Model
- Taker fee `4.5 bp` + tiered slippage (`2.0 / 6.0 bp`), multiplied by `cost_mult` (`2.0` for double-cost stress).
- Causal delisting exit: held at `t - 1` with missing/non-positive price at `t` pays `100 bp * cost_mult`.

## 3. Split, Controls & Pre-Registered Dev Bar

- **Split:**
  - Development: `2022-03-01..2024-12-31` (1,037 days, 2.84 years).
  - Holdout: `2025-01-01..2026-09-30` (638 days) — **STRICTLY SEALED** behind `HoldoutGuard` (`reports/funding_dispersion_carry_holdout_opened.txt`), opened NEVER unless every single dev bar passes.
- **Controls (50 deterministic draws each):**
  1. **Cross-sectional permutation control:** permutes coin columns of $w$ (exact same $s_t$ cash path, gross, universe, and costs).
  2. **Random-timing scaler control:** circularly shifts $s_t$ by random offsets $k \in [30, T-30]$ and applies to real $w^{\text{base}}$ (exact same time-in-market / average gross, random regime timing).
- **Development Pass Bar (ALL required):**
  1. Net Sharpe `>= 0.75` and Newey-West lag-7 `t >= 2.0`.
  2. Double-cost Sharpe `> 0.0` AND 1-day-extra-late (`shift(2)`) Sharpe `> 0.0`.
  3. Max drawdown `< 15.0%`.
  4. Strictly beats unscaled lagged carry Sharpe (`sharpe > unscaled_sharpe`) AND reduces annual turnover by `>= 15.0%`.
  5. Beats cross-sectional permutation control by `>= +2.0 sd` AND beats random-timing scaler control mean.
  6. Deflated Sharpe Ratio reported at `REGISTRY_TRIALS = 320` (`FIRM_SR_SD = 0.91`).
- **One cluster, one trial (Cluster 319).**
