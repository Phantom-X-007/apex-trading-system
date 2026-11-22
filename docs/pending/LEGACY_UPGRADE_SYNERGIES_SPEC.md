# DRAFT Quant Specification & Blueprint: Legacy-to-Frontier Strategy Upgrade & Creative Synergy Super-Engine (`legacy_upgrade_synergies`)

**Status:** DRAFT pre-registration mathematical specification & offline engineering blueprint.
**Registry integrity:** **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is **unchanged**; **zero** edits to any existing registered strategy module (`hl_shadow.py`, `carry_maker24.py`, `bayes_band`, `unlock_hl`, `weekend_fade`); **zero** live order paths; `advisory_only = True` on every report and portfolio output.

- **Implementation module:** [`apex/strategies/legacy_upgrade_synergies.py`](../../apex/strategies/legacy_upgrade_synergies.py) (pure Python stdlib + `numpy`/`pandas` only; zero network calls; zero ambient file I/O; zero signing/keys; strictly JSON-safe with `allow_nan=False`).
- **Verification suite:** [`tests/test_legacy_upgrade_synergies.py`](../../tests/test_legacy_upgrade_synergies.py).
- **Constitutional basis:** `docs/GROUND_TRUTH.md` §0 (Domain boundaries, Determinism, Causal invariants), §1 (Hyperliquid & cross-venue fees, slippage, funding sign conventions), §4 (Mainnet pilot caps: `max_coin = 0.05`, `max_gross = 2.0`, `max_net = 0.25`, `max_dd = 0.10`), §5 (Research discipline, DSR@320, `FIRM_SR_SD = 0.91`), §6 (Quant engineering mandates: math spec first, execution realism, statistical skepticism, lookahead shuffling test, pure signal functions).

---

## 0. Domain Contracts & Honest Head-to-Head A/B Attribution Protocol

### 0.1 Closed-Bar Causality & Execution Lag
1. **Timestamp convention:** Every bar $t \in \{0, 1, \dots, T-1\}$ is labelled by its naive UTC open timestamp and closes at $t + \Delta t$.
2. **Strict causal filtration $\mathcal{F}_t$:** Every feature, rolling volatility, rolling beta, squeeze-magnet indicator, Hawkes jump intensity, expanding meta-labeler fit, regime probability, drift throttle, and target weight $w_t$ computed at bar $t$ depends **exclusively** on data at timestamps $\le t$.
3. **One-bar execution lag (`shift(1)` rule):** Target weights $w_t$ decided at bar $t$'s close take effect over bar $t+1$:
   $$w^{\text{held}}_t = w_{t-1} \quad (t \ge 1), \qquad w^{\text{held}}_0 = \mathbf{0}.$$
   Rebalance turnover at bar $t$ is $\Delta w_t = w^{\text{held}}_t - w^{\text{held}}_{t-1}$, and any routing/cost parameters (e.g., passive ALO maker vs IOC taker decision) for $\Delta w_t$ use strictly $\mathcal{F}_{t-1}$ information.
4. **Lookahead invariance guarantee (`GROUND_TRUTH.md §0.6`):** Arbitrarily permuting, scaling, or corrupting any market inputs at indices $s > T_{\text{cut}}$ produces **bit-for-bit identical** weights, signals, intermediate lever PnLs, and net returns for all $t \le T_{\text{cut}}$.

### 0.2 Realistic Execution Cost & Funding Conventions (`GROUND_TRUTH.md §1.1`)
- **Hyperliquid perpetuals (base tier):** taker `4.5 bp`, maker `1.5 bp`, half-spread/slippage `2.0 bp` (top-10 liquid) or `6.0 bp` (smaller coins).
- **Hyperliquid spot:** taker `7.0 bp`, maker `4.0 bp`.
- **Builder (HIP-3 `xyz:`) markets:** conservative standard taker `9.0 bp` (`desk/execution.py:51`), growth-mode taker `0.9 bp` (opt-in flag only), weekend double slippage (`4.0 bp` per side default).
- **Funding sign convention:** Published per-bar rate $f_{i,t} > 0$ means **longs pay and shorts receive**. Per-bar funding PnL on held weight $w^{\text{held}}_{i,t}$ is:
  $$\text{PnL}^{\text{fund}}_{i,t} = - w^{\text{held}}_{i,t} \cdot f_{i,t}.$$
- **No mid fills:** Every entry, exit, rebalance, beta hedge, and instrument switch pays spread + venue fee explicitly.

### 0.3 Exact Additive Telescoping Attribution Theorem
To prevent double-counting, cherry-picking, or residual "unexplained" PnL when composing $M$ upgrade levers onto a legacy baseline, every evaluator constructs an ordered strictly causal stage chain:
$$S_0 \text{ (Untouched Baseline)} \longrightarrow S_1 \longrightarrow S_2 \longrightarrow \dots \longrightarrow S_M \text{ (Full Upgraded Strategy)}.$$
Let $R^{(k)}_t$ denote the bar-$t$ simple net return of stage $S_k$. The incremental bar-$t$ return of lever $k$ is:
$$\Delta^{(k)}_t = R^{(k)}_t - R^{(k-1)}_t, \qquad U_k = \sum_{t=0}^{T-1} \Delta^{(k)}_t.$$
By telescoping cancellation, on every bar $t$ and cumulatively across the sample:
$$\sum_{k=1}^{M} \Delta^{(k)}_t \equiv R^{(M)}_t - R^{(0)}_t, \qquad \sum_{k=1}^{M} U_k \equiv \sum_{t=0}^{T-1} \big(R^{(M)}_t - R^{(0)}_t\big) = U_{\text{total}}$$
holds **identically to floating-point machine precision** ($< 10^{-9}$).

### 0.4 Honest Verdict Protocol (`KEEP_UPGRADE` vs `REJECT_NO_EDGE`)
Every upgrade combo is judged on **net-of-all-costs** head-to-head performance against its untouched legacy baseline using the firm-wide statistical skepticism suite (annualized Net/Gross Sharpe, Sortino, Max Drawdown, Calmar, Newey-West HAC $t$-stat, Probabilistic Sharpe Ratio `PSR`, and Bailey–López de Prado Deflated Sharpe Ratio `DSR` deflated at `REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`).

An upgrade receives `verdict = "KEEP_UPGRADE"` **if and only if ALL four pre-registered gates pass**:
1. **Material Net Sharpe uplift:** $\Delta \text{SR}_{\text{net}} = \text{SR}^{\text{upg}}_{\text{net}} - \text{SR}^{\text{base}}_{\text{net}} \ge \Delta_{\min}$ (default `0.05`).
2. **Positive absolute Net Sharpe:** $\text{SR}^{\text{upg}}_{\text{net}} > 0.0$ (improving a deeply losing strategy from `-2.0` to `-1.5` is NOT a deployable edge).
3. **Positive net PnL uplift:** $U_{\text{total}} = \sum_t (R^{\text{upg}}_t - R^{\text{base}}_t) > 0.0$ (gross gains must survive all fees, funding, slippage, and switching costs).
4. **No drawdown blowup:** $\text{MaxDD}^{\text{upg}} \le \text{MaxDD}^{\text{base}} + \delta_{\text{dd}}$ (default $\delta_{\text{dd}} = 0.02$, i.e., upgrade cannot worsen peak-to-trough drawdown by more than 2 percentage points).

If **any** gate fails — for example when execution fees, switching friction, adverse selection, or hedge drag erase the gross alpha — the engine reports `verdict = "REJECT_NO_EDGE"` with explicit machine-readable `verdict_reasons` (`"insufficient_sharpe_uplift"`, `"non_positive_upgraded_sharpe"`, `"negative_net_pnl_uplift"`, `"cost_erased_edge"`, `"drawdown_degradation"`).

---

## 1. Combo 1 — `hl_core_v2_turbo` (`evaluate_carry_v2_upgrade_causal`)

### 1.1 Untouched Legacy Benchmark (`hl_core_baseline`)
Preserves APEX's foundational `hl_core` book (`0.50 * binance_carry + 0.50 * hype_carry`, `apex/fund/hl_shadow.py` & `docs/HL_EDGE.md` cluster 51):
- **Binance-ranked cross-sectional carry (`50%` budget):** At bar $t$, compute strictly causal trailing `funding_window` (default `7` bars) mean funding rate on `signal_funding` (with optional `signal_lag_bars` for 1-day archive parity) and trailing `vol_window` (`20` bars) return volatility $\hat{\sigma}_{i,t}$. Short the top quantile (`1/3`) paying highest funding; long the bottom quantile (`1/3`) paying lowest funding; inverse-vol size each side; cap every coin at $|w_{i,t}| \le c_{\max}$ (`0.05` pilot cap) and gross at $G^{\text{carry}}_{\max}$.
- **Delta-neutral `hype_carry` (`50%` budget):** Long spot HYPE + short perp HYPE at capital factor `1.5` (`hype_notional = hype_sleeve_share / 1.5`), collecting `hype_funding` net of margin borrow drag.
- **Baseline friction:** Executed unconditionally via IOC taker (`4.5 bp` taker + half-spread), holding idle margin cash in `0%`-yield USDC.

### 1.2 Four Orthogonal, Strictly Causal Profit Levers (`S0 -> S1 -> S2 -> S3 -> S4`)

1. **Stage `S0 -> S1` — Causal Squeeze-Magnet Veto (`squeeze_veto_uplift`):**
   - For any coin $i$ with a baseline short weight $w^{(0)}_{i,t} < 0$, compute causal short-squeeze pressure:
     $$q_{i,t} = w_{\text{liq}} \cdot L^{\text{mag}}_{i,t} + w_{\text{mom}} \cdot \max\!\big(0,\; z^{\text{mom}}_{i,t} - 1.0\big) \cdot \mathbb{1}\!\big\{\bar{f}_{i,t} > 0\big\},$$
     where $L^{\text{mag}}_{i,t} \ge 0$ is the causal upward liquidation-magnet cluster pressure (supplied or causally inferred from upward breakout + vol expansion + high funding crowding) and $z^{\text{mom}}_{i,t}$ is the 3-bar upward return z-score strictly using data $\le t$.
   - When $q_{i,t} \ge \tau_{\text{sq}}$ (default `1.0`), multiply short weight by:
     $$\gamma_{i,t} = \operatorname{clip}\!\left(1.0 - \frac{q_{i,t} - \tau_{\text{sq}}}{\tau_{\text{full}} - \tau_{\text{sq}}},\; \gamma_{\min},\; 1.0\right), \qquad w^{(1)}_{i,t} = \gamma_{i,t} \cdot w^{(0)}_{i,t}.$$
   - Also trims the `hype_carry` short-perp leg if trailing HYPE funding turns deeply negative beyond `-hype_neg_funding_veto`.

2. **Stage `S1 -> S2` — L1 / Dynamic Turnover Smoothing (`turnover_smoothing_uplift`):**
   - Applies Garleanu-Pedersen partial adjustment + L1 cost-aware no-trade band (`C190 net_band` parity) while **never** delaying risk reductions or squeeze-veto exits:
     - If $w^{(1)}_{i,t} = 0$ or (squeeze active and $|w^{(1)}_{i,t}| < |w^{(2)}_{i,t-1}|$) or $|w^{(2)}_{i,t-1}| > c_{\max}$: execute $w^{(1)}_{i,t}$ immediately.
     - Otherwise compute $w^{\text{gp}}_{i,t} = (1 - \alpha_{\text{gp}}) w^{(2)}_{i,t-1} + \alpha_{\text{gp}} w^{(1)}_{i,t}$; if $|w^{\text{gp}}_{i,t} - w^{(2)}_{i,t-1}| \le \delta_{\text{band}}$, hold $w^{(2)}_{i,t} = w^{(2)}_{i,t-1}$, else $w^{(2)}_{i,t} = w^{\text{gp}}_{i,t}$, re-enforcing coin and gross caps.
   - Cuts unnecessary daily churn by 30%+ without mutating core funding exposure.

3. **Stage `S2 -> S3` — Adverse-Selection-Aware Maker Execution (`maker_execution_uplift`):**
   - Preserves exact weights $w^{(3)}_t = w^{(2)}_t$.
   - At bar $t-1$, evaluate causal orderflow toxicity $\tau_{i,t-1} \in [0, 1]$ (supplied VPIN/microprice toxicity or causally estimated from recent return/vol impulse) and urgency (squeeze-veto reduction forces IOC taker).
   - If not urgent and $\tau_{i,t-1} \le \tau_{\text{cap}}$ (default `0.55`): post passive ALO with expected causal fill fraction $f^{\text{mk}}_{i,t-1} = p_{\text{base}} (1 - 0.5 \tau_{i,t-1} / \tau_{\text{cap}})$.
     - Passive slice pays `maker_fee_bp` (`1.5 bp`) + explicit adverse-selection markout `maker_adverse_scale_bp * tox` (and avoids crossing `half_spread_bp`).
     - Unfilled slice $(1 - f^{\text{mk}}_{i,t-1})$ sweeps via IOC taker (`taker_fee_bp + half_spread_bp`).
   - If urgent or $\tau_{i,t-1} > \tau_{\text{cap}}$: sweeps 100% via IOC taker (zero passive adverse-selection tail).

4. **Stage `S3 -> S4` — Tokenized T-Bill Margin Collateral Yield Stack (`collateral_yield_uplift`):**
   - Preserves exact weights $w^{(4)}_t = w^{(3)}_t$ and exact execution.
   - Let $M^{\text{used}}_t = \min(1.0,\; m_{\text{req}} \sum_i |w^{(3)}_{i,t-1}| + m_{\text{hype}} \cdot \text{hype\_active}_t)$ be active margin consumed.
   - Idle margin buffer $B^{\text{idle}}_t = \max(0.0,\; 1.0 - M^{\text{used}}_t)$ earns tokenized T-bill yield (`tbill_yield_apr` $\in [4.5\%, 6.5\%]$, default `5.25%`) net of collateral haircut $h$ (`5%` default) and management/wrap fee $c_{\text{col}}$ (`25 bp/yr` default):
     $$y^{\text{col}}_t = \frac{B^{\text{idle}}_t \cdot \big(\text{tbill\_yield\_apr} \cdot (1 - h) - c_{\text{col}}\big)}{P_{\text{ann}}}.$$

**Exact identity:** `collateral_yield_uplift + squeeze_veto_uplift + turnover_smoothing_uplift + maker_execution_uplift == cumulative_pnl_uplift`.

---

## 2. Combo 2 — `weekend_fade_v2_meta` (`evaluate_weekend_fade_v2_causal`)

### 2.1 Untouched Legacy Benchmark (`weekend_fade_baseline`)
- Preserves the exact HIP-3 builder-market trigger (`docs/GROUND_TRUTH.md §1.1`, `apex/app/guide.py:47-53`):
  - Measure weekend move $m_{i,k}$ from `Sat 00:00 UTC` to `Sun 20:00 UTC`.
  - Eligible iff $|m_{i,k}| \ge 0.01$ (`1.0%`) and trailing `daily_volume_usd >= $1,000,000`.
  - Enter at `Sun 20:00 UTC` with opposing direction $d_{i,k} = -\operatorname{sign}(m_{i,k})$, sized by inverse volatility across triggered markets (`max_coin = 0.25` or pilot `0.05`, total gross $\le 1.0$), exit at `Mon 04:00 UTC`.
  - Charge round-trip builder fees (`9.0 bp` standard or `0.9 bp` growth mode) + double weekend slippage (`4.0 bp/side`) + 8h funding.

### 2.2 Strictly Causal Vol Conditioning + Purged Expanding Meta-Labeling (`S0 -> S1 -> S2`)
1. **Stage `S0 -> S1` — Causal Volatility-Regime Conditioning (`vol_regime_conditioning_uplift`):**
   - Uses strictly causal `vol_regime_z` known at `Sun 20:00 UTC`: when market/asset vol regime spikes above `vol_shock_z` (default `2.0`), real macro-news continuation risk dominates thin-crowd mean-reversion, smoothly scaling size down via:
     $$\psi^{\text{vol}}_{i,k} = \max\!\Big(\psi_{\min},\; 1.0 - \kappa_v \max(0,\; z^{\text{vol}}_{i,k} - z_{\text{shock}})\Big).$$
2. **Stage `S1 -> S2` — Purged Expanding-Window Regularized Logistic Meta-Labeler (`meta_labeling_sizing_uplift`):**
   - Feature vector $x_{i,k}$ strictly known at `Sun 20:00 UTC`:
     1. Move sigma magnitude $z^{\text{move}}_{i,k} = |m_{i,k}| / \max(\hat{\sigma}_{i,k}, 10^{-4})$,
     2. Weekend thinness $-\ln(\text{depth}_{i,k} / \text{ref\_depth})$,
     3. Volatility regime $z^{\text{vol}}_{i,k}$,
     4. Shock interaction $|m_{i,k}| \cdot \max(0, z^{\text{vol}}_{i,k})$.
   - **Strict purge/embargo training set:**
     $$\mathcal{D}_k = \big\{j : \text{exit\_time}_j \le \text{entry\_time}_k - \Delta_{\text{embargo}} \;\land\; \text{weekend\_id}_j < \text{weekend\_id}_k\big\}.$$
     Zero contemporaneous leakage across markets within the same weekend!
   - Target meta-label $y_j = \mathbb{1}\{\text{net\_trade\_return}_j > 0\}$.
   - Fit deterministic L2-regularized logistic regression (IRLS Newton-Raphson, `l2_reg = 2.0`, standardized strictly on $\mathcal{D}_k$) to predict $\hat{p}_{i,k} \in (0, 1)$, shrunk smoothly toward empirical prior during early expanding windows.
   - Continuous bet-sizing multiplier `meta_size` $\in [0.0, 1.0]$:
     $$\text{meta\_size}_{i,k} = \operatorname{clip}\!\left(\frac{\hat{p}_{i,k} - p_{\text{veto}}}{p_{\text{full}} - p_{\text{veto}}},\; 0.0,\; 1.0\right)$$
     with defaults $p_{\text{veto}} = 0.45$, $p_{\text{full}} = 0.62$. Real macro shocks ($\hat{p} \le 0.45$) are cleanly cut to `0`, while high-probability thin-crowd overshoots ($\hat{p} \ge 0.62$) keep full `1.0` pilot sizing!

**Exact identity:** `vol_regime_conditioning_uplift + meta_labeling_sizing_uplift == cumulative_pnl_uplift`.

---

## 3. Combo 3 — `bayes_trend_v2_smart` (`evaluate_trend_v2_causal`)

### 3.1 Untouched Legacy Benchmark (`bayes_band_baseline`)
- Multi-lookback Bayesian trend posterior averaged across `lookbacks` (default `(30, 60, 120)` bars):
  $$z_{i,L,t} = \frac{\sum_{s=t-L+1}^t \ln(P_{i,s}/P_{i,s-1})}{\hat{\sigma}_{i,L,t}\sqrt{L} + \varepsilon}, \qquad s_{i,t} = \frac{1}{|\mathcal{L}_t|} \sum_{L \in \mathcal{L}_t} \big(2\Phi(z_{i,L,t}) - 1\big) \in (-1, 1).$$
- Volatility-targeted per-coin sizing with `drift_band = 0.25` re-sizing hysteresis, capped at `max_coin` (`0.05`) and `max_gross` (`2.0`).
- Always holds **perpetual swaps**, paying `perp_funding[t]` on every bar and perp taker + half-spread costs on turnover.

### 3.2 Three Strictly Causal Profit & Defense Levers (`S0 -> S1 -> S2 -> S3`)
1. **Stage `S0 -> S1` — Chop-Regime Down-Weighting (`chop_regime_uplift`):**
   - Causal Kaufman Efficiency Ratio over `chop_window` (default `24` bars):
     $$\text{ER}_{i,t} = \frac{|P_{i,t} - P_{i,t-W}|}{\sum_{s=t-W+1}^t |P_{i,s} - P_{i,s-1}| + \varepsilon} \in [0, 1].$$
   - Smoothly down-weights trend exposure in sideways/choppy regimes ($\text{ER}_{i,t} \le \text{er\_low}$) down to `chop_min_mult` (`0.15`), preserving `1.0x` exposure in directional trends ($\text{ER}_{i,t} \ge \text{er\_high}$).
2. **Stage `S1 -> S2` — Hawkes/Vol Crash-Cascade Vol-Target Compression (`crash_defense_uplift`):**
   - Maintains strictly causal self-exciting Hawkes downward-jump intensity:
     $$\lambda_t = e^{-\beta_{\text{hawkes}}} \lambda_{t-1} + \alpha_{\text{hawkes}} \cdot \max\!\left(0,\; \frac{-r^{\text{mkt}}_t}{\hat{\sigma}^{\text{mkt}}_{t-1}} - z_{\text{jump}}\right)$$
     plus causal fast-vs-slow volatility expansion ratio. Compresses gross vol-target smoothly to $m^{\text{crash}}_t \in [0.25, 1.0]$ during liquidation cascades.
3. **Stage `S2 -> S3` — Perp-vs-Quarterly-Future Funding-Aware Instrument Router (`funding_router_uplift`):**
   - Preserves the **exact directional weights** $w^{(3)}_t = w^{(2)}_t$ (identical price exposure).
   - For long trend legs ($w^{(2)}_{i,t} > 0$), compares causal EMA perp funding $\bar{f}^{\text{perp}}_{i,t}$ vs causal EMA quarterly future roll cost $\bar{f}^{\text{fut}}_{i,t}$.
   - Hysteresis switching rule (prevents cost thrashing):
     - `PERP -> QUARTERLY_FUTURE` iff $\bar{f}^{\text{perp}}_{i,t} - \bar{f}^{\text{fut}}_{i,t} > h_{\text{enter}}$ (amortizing full close+open+switch cost over `expected_hold_bars`).
     - `QUARTERLY_FUTURE -> PERP` iff $\bar{f}^{\text{fut}}_{i,t} - \bar{f}^{\text{perp}}_{i,t} > h_{\text{exit}}$ or position becomes non-positive.
   - Explicitly charges full leg-switch execution friction (`2 * (taker_fee_bp + half_spread_bp) + future_switch_cost_bp`) on the switched notional whenever instrument changes.

**Exact identity:** `chop_regime_uplift + crash_defense_uplift + funding_router_uplift == cumulative_pnl_uplift`.

---

## 4. Combo 4 — `unlock_v2_beta_neutral` (`evaluate_unlock_v2_causal`)

### 4.1 Untouched Legacy Benchmark (`unlock_baseline`)
- Shorts coins with pre-announced 14-day supply unlock `unlock_schedule[t, c] >= min_unlock_pct` (`2.0%` default), sized by unlock pressure / inverse volatility, capped at `max_coin` (`0.05`) and `max_short_gross`.
- Vulnerable to two documented failure modes (`apex/app/guide.py:46`): (a) broad BTC/market bull rallies lifting high-beta unlock shorts, and (b) deeply negative crowded short funding wiping out unlock alpha.

### 4.2 Two Strictly Causal Upgrade Levers (`S0 -> S1 -> S2`)
1. **Stage `S0 -> S1` — Borrow / Negative-Funding Floor Filter (`funding_filter_uplift`):**
   - Computes strictly causal trailing funding $\bar{f}_{i,t}$ and expected 14-day net edge:
     $$\hat{E}_{i,t} = \kappa_{\text{unlock}} \cdot \text{unlock\_pct}_{i,t} + \bar{f}_{i,t} \cdot H_{\text{bars}} - c_{\text{rt}}.$$
   - Vetoes (`w = 0`) any unlock short whose expected net edge $\hat{E}_{i,t} \le \text{min\_net\_edge}$ OR whose annualized negative funding cost exceeds `max_neg_funding_apr` (`40%` APR default).
2. **Stage `S1 -> S2` — Causal Rolling Beta / PCA Market Neutralization (`beta_neutralization_uplift`):**
   - Estimates strictly causal rolling beta $\hat{\beta}_{i,t}$ against BTC (or top-1 causal market factor) over trailing `[t - beta_window + 1 .. t]` with Bayesian shrinkage toward `1.0` during warmup:
     $$\hat{\beta}_{i,t} = \operatorname{clip}\!\left(\omega_t \frac{\operatorname{Cov}_t(r_i, r_{\text{mkt}})}{\operatorname{Var}_t(r_{\text{mkt}}) + \varepsilon} + (1 - \omega_t) \cdot 1.0,\; 0.0,\; \beta_{\max}\right).$$
   - Adds offsetting market/BTC hedge $w^{\text{hedge}}_t = -\sum_i w^{(1)}_{i,t} \hat{\beta}_{i,t}$ (either in `btc_col` or distributed across liquid non-unlock market basket), explicitly charging full taker + spread + funding on the hedge leg!

**Exact identity:** `funding_filter_uplift + beta_neutralization_uplift == cumulative_pnl_uplift`.

---

## 5. Combo 5 — `apex_all_weather_superstack` (`run_all_weather_superstack_audit`)

Unifies upgraded legacy sleeves (`hl_core_v2_turbo`, `weekend_fade_v2_meta`, `bayes_trend_v2_smart`, `unlock_v2_beta_neutral`) with frontier institutional sleeves (`multi_venue_basis`, `peg_lst_pendle`, `vol_gamma_scalp`, `crypto_6factor`, `flashloan_oev`) under a single strictly causal central book:

1. **Central-Book Internal Netting (Triangle-Inequality Proof):**
   For post-cap-aligned sleeve coin weights $\tilde{u}^{(s)}_{c,t}$ with $\sum_s \tilde{u}^{(s)}_{c,t} = w^{\text{netted}}_{c,t}$:
   $$\tau^{\text{netted}}_t = \sum_c \left|w^{\text{netted}}_{c,t} - w^{\text{netted}}_{c,t-1}\right| \le \sum_c \sum_s \left|\tilde{u}^{(s)}_{c,t} - \tilde{u}^{(s)}_{c,t-1}\right| = \tau^{\text{siloed}}_t.$$
   Avoided turnover $\tau^{\text{avoided}}_t = \tau^{\text{siloed}}_t - \tau^{\text{netted}}_t \ge 0$ yields exact external execution fee savings $\tau^{\text{avoided}}_t \cdot (\text{taker\_bp} + \text{half\_spread\_bp}) \cdot 10^{-4}$.

2. **Strictly Causal 4-State Regime Tilt:**
   Classifies market returns at bar $t$ into calibrated simplex probabilities over `{CALM_CARRY, TRENDING_MOMENTUM, STRESS_LIQUIDATION, CHOPPY_MEAN_REVERT}` (strictly using data $\le t$) and tilts sleeve budgets using pre-registered archetype multipliers (up-weighting `vol_gamma_scalp` & `flashloan_oev` during `STRESS_LIQUIDATION`, `hl_core_v2_turbo` & `multi_venue_basis` during `CALM_CARRY`, `bayes_trend_v2_smart` during `TRENDING_MOMENTUM`, and `weekend_fade_v2_meta` during `CHOPPY_MEAN_REVERT`).

3. **Online Drift & Drawdown Throttle:**
   - Sleeve-level drift throttle smoothly scales down sleeves exhibiting statistically significant trailing negative drift or sleeve drawdown (strictly causal).
   - Portfolio-level drawdown ladder (`GROUND_TRUTH.md §4`: `dd_start = 0.03`, `dd_hard = 0.10`) smoothly reduces gross leverage as portfolio drawdown deepens.

4. **Hard Post-Netting Pilot Risk Cap Projection (`GROUND_TRUTH.md §4`):**
   Every bar $t$ enforces simultaneously via contractive alternating projection:
   $$|w_{c,t}| \le 0.05 \quad \forall c, \qquad \sum_c |w_{c,t}| \le 2.0, \qquad \left|\sum_c w_{c,t}\right| \le 0.25.$$

5. **Exact 3-Lever Superstack Decomposition (`S0 -> S1 -> S2 -> S3`):**
   - `S0`: Static equal-budget siloed (unnetted) multi-sleeve benchmark (paying per-sleeve external turnover).
   - `S1`: Add **Central-Book Internal Netting** -> `internal_netting_uplift`.
   - `S2`: Add **Causal 4-State Regime Tilt** -> `regime_tilt_uplift`.
   - `S3`: Add **Online Drift & Drawdown Throttle** -> `drift_drawdown_throttle_uplift`.
   - **Exact identity:** `internal_netting_uplift + regime_tilt_uplift + drift_drawdown_throttle_uplift == cumulative_pnl_uplift`.

6. **Portfolio Diagnostics & Transparent Ranking:**
   - Sleeve-by-sleeve return correlation matrix, Choueifaty–Coignard **Diversification Ratio** $\text{DR} = (\sum_s \bar{\lambda}_s \sigma_s) / \sigma_{\text{port}} \ge 1.0$, regime occupancy shares, and deterministic ranking of every evaluated combo (`KEEP_UPGRADE` vs `REJECT_NO_EDGE`).

---

## 6. Verification & Acceptance Test Matrix

All acceptance checks are implemented offline and deterministically in [`tests/test_legacy_upgrade_synergies.py`](../../tests/test_legacy_upgrade_synergies.py):
1. **Mandatory Lookahead Shuffling Invariance (`GROUND_TRUTH.md §0.6`):** Bit-for-bit invariance of all outputs at $t \le T_{\text{cut}}$ under extreme future mutation/shuffling for all **5** evaluators (`carry_v2`, `weekend_fade_v2`, `trend_v2`, `unlock_v2`, `superstack`).
2. **Exact Additive Lever Decomposition:** `abs(sum(lever_attribution.values()) - cumulative_pnl_uplift) < 1e-9` across all 5 evaluators.
3. **Economic & Alpha Proof Tests:**
   - Carry v2 improves Net Sharpe and yields positive uplift across all 4 levers on realistic squeeze + churn + idle-margin data.
   - Weekend Fade v2 cuts macro-news shocks while keeping thin-crowd overshoots at full sizing, improving Net Sharpe.
   - Trend v2 saves exact funding carry when perp funding spikes above future roll, cuts choppy whipsaw losses, and compresses crash-cascade drawdowns.
   - Unlock v2 removes broad BTC-rally beta loss while preserving idiosyncratic unlock alpha and vetoing toxic negative-funding shorts.
   - All-Weather Superstack enforces `max_coin <= 0.05`, `max_gross <= 2.0`, `|net| <= 0.25` on every bar and proves strictly positive internal netting fee savings (`netted_turnover < sum_sleeve_turnover`).
4. **Honest Rejection Protocol:** Synthetic adverse-cost / zero-edge scenarios trigger `verdict == "REJECT_NO_EDGE"` with explicit `verdict_reasons`.
5. **Serialization & Purity Audit:** `json.dumps(..., allow_nan=False)` succeeds on every report and `SynergyStackResult`, `advisory_only is True`, and AST inspection verifies zero forbidden I/O, network, subprocess, or signing imports.
