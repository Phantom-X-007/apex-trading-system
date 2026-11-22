# Pre-Registration Math Spec: `STRAT_STAT_ARB_PCA` — Cross-Sectional Rolling PCA Eigenportfolio Residual Mean-Reversion & Cointegration Engine

- **Status:** Pre-registration draft (`docs/pending/STRAT_STAT_ARB_PCA.md`) written strictly **before** any production historical or holdout evaluation (`docs/GROUND_TRUTH.md` §0.3, §5, §6.6).
- **Registry Governance:** One cluster, one trial. The main agent merges this spec into `docs/HL_EDGE.md`, assigns the cluster number, and increments `apex/trials.py:REGISTRY_TRIALS` by `+1` (from `320` to `321` as of checkout `41da8bd`).
- **Deployment Posture:** Ships **OFF / research-only** (`apex/strategies/stat_arb_pca.py` is pure offline math: zero I/O, zero network, zero order routing). Passing research gates earns a forward paper shadow run only — never owner capital without explicit authorization (`AGENTS.md`, `docs/GROUND_TRUTH.md` §5).

---

## 1. Economic Hypothesis

Perpetual futures returns across crypto sectors (BTC benchmark, ETH/L1 smart-contract beta, DeFi/infra, high-beta mid-caps and memes) share a low-dimensional common covariance structure driven by macro liquidity, stablecoin flows, and cross-margin liquidation waves. When retail directional flow, localized perp funding squeezes, or uneven market-maker inventory pushes an individual perpetual away from its multi-factor fair value, its **cumulative idiosyncratic residual** after hedging out the dominant eigenportfolios exhibits transient, stationary mean reversion (Avellaneda & Lee 2010).

Why eigenportfolio residual mean-reversion dominates unhedged single-pair divergence:
1. **Faster convergence and lower residual variance:** Hedging each coin against the top $K$ rolling principal eigenportfolios removes both market beta and sector rotation variance, shortening the residual half-life $\tau_{1/2}$ relative to arbitrary bilateral pairs whose common sector drift remains unhedged.
2. **Adaptive factor structure without static sector labels:** Crypto sector taxonomy mutates across cycles (L1s, AI, RWAs, perp DEXs); strictly causal rolling SVD extracts the empirical factor subspace directly from trailing standardized returns without lookahead sector relabelling (`docs/GROUND_TRUTH.md` §6.1).
3. **Double structural gating:** Requiring bounded Ornstein-Uhlenbeck (OU) mean-reversion speed ($\tau_{\min} \le \tau_{1/2} \le \tau_{\max}$, $0 < b < 1$) alongside Engle-Granger cointegration and CUSUM structural-break screening filters out trending unit-root divergences and post-hack/post-announcement regime breaks before capital is risked.
4. **Cost-aware turnover throttling:** Prior APEX stat-arb clusters (`pca_statarb` C76 and `statarb_slow` C87; see `docs/pending/statarb_band.md`) showed strong gross Sharpe (`~1.21–1.23`) eroded heavily by naive daily re-churn. Hysteresis exit bands (`entry_s = 1.5`, `exit_s = 0.35`) combined with exact neutrality-preserving deadband throttling (`min_trade_delta = 0.005`) suppress fee-burning micro-rebalances while retaining full exit responsiveness when residuals revert or regimes break.

---

## 2. Clock Domains, Units & Causal Indexing (`GROUND_TRUTH.md` §0.2 & §2)

- **Time zone:** Naive UTC everywhere.
- **Bar convention:** Bar $t$ is labelled by its open timestamp and closes at $t + \Delta t$ (default $\Delta t = 1.0\text{ h}$ on 24/7 Hyperliquid perpetuals, $8{,}760$ bars/year). Only fully closed bars at or before decision time $t$ may enter signals.
- **Simple bar returns:** For positive finite closes $P_{i,t} > 0$,
  $$r_{i,t} = \frac{P_{i,t}}{P_{i,t-1}} - 1.$$
  Missing or non-positive prices are never forward-filled across delisting gaps.
- **Decision-to-execution causality:** Target portfolio weights $w(t)$ computed from data $\le t$ are executed at the bar $t \to t+1$ transition:
  - Held position during bar $t+1$: $h(t+1) = w(t)$ (with $h(0) = 0$).
  - Bar $t+1$ earns price return $h(t+1)^\top r_{t+1}$ and pays/receives bar $t+1$ hourly funding $-h(t+1)^\top f_{t+1}$.
  - Rebalance turnover $\text{TO}_{t+1} = \|h(t+1) - h(t)\|_1$ pays execution costs at bar $t+1$.
- **Arrival latency stress:** Parameter `signal_lag` (default `0`; set `signal_lag = 1` for one-bar-late stress) delays the signal index to $t - \text{signal\_lag}$ while still enforcing current-bar eligibility and neutrality constraints.

---

## 3. Exact Mathematical Specification

### 3.1 Strictly Causal Rolling PCA Eigenportfolios (`fit_causal_pca_residuals`)

At decision bar $t \ge W$ (default lookback $W = 168$ hourly bars = 7 days), let $R_{t-1} \in \mathbb{R}^{W \times N}$ denote the **strictly 1-bar lagged** return matrix spanning bars $[t - W, \dots, t - 1]$ (strictly $< t$).

1. **Asset eligibility in window:** Coin $j$ is valid for PCA estimation iff all $W$ entries in $R_{t-1, \cdot, j}$ are finite and its sample standard deviation satisfies $\sigma_j = \text{sd}_{\text{ddof}=1}(R_{t-1, \cdot, j}) > 10^{-12}$. Let $M$ be the number of valid coins (require $M \ge \text{min\_assets}$, default `4`).
2. **Standardization:** On valid submatrix $R_{\text{sub}} \in \mathbb{R}^{W \times M}$:
   $$\mu_j = \frac{1}{W} \sum_{\tau=t-W}^{t-1} R_{\tau, j}, \qquad Z_{\tau, j} = \frac{R_{\tau, j} - \mu_j}{\sigma_j}.$$
3. **Deterministic thin SVD:**
   $$Z = U \Sigma V^\top, \qquad K_{\text{eff}} = \min(K, M - 1, W - 1).$$
   To guarantee bit-for-bit determinism across BLAS/LAPACK implementations, each singular vector $v_k = V_{\cdot, k}$ ($k = 1, \dots, K_{\text{eff}}$) is sign-canonicalized so its largest-magnitude coordinate (first index on exact tie) is strictly positive, flipping $u_k$ simultaneously.
4. **Eigenportfolios, loadings, explained variance & in-window residuals:**
   - Top-$K$ standardized right singular vectors: $V_K \in \mathbb{R}^{M \times K_{\text{eff}}}$.
   - Eigenportfolio weights in return space: $Q_K = \text{diag}(\sigma^{-1}) V_K$.
   - Orthogonal factor realizations: $F_{\text{past}} = Z V_K = U_K \Sigma_K = (R_{\text{sub}} - \mathbf{1}\mu^\top) Q_K$.
   - Raw-return factor loadings: $B = \text{diag}(\sigma) V_K \in \mathbb{R}^{M \times K_{\text{eff}}}$, satisfying exact OLS orthogonality $F_{\text{past}}^\top (R_{\text{sub}} - \mathbf{1}\mu^\top - F_{\text{past}} B^\top) = 0$.
   - Explained variance ratios:
     $$\text{EVR}_k = \frac{\Sigma_{k,k}^2}{\sum_{m=1}^{\min(W, M)} \Sigma_{m,m}^2}, \qquad k = 1, \dots, K_{\text{eff}}.$$
   - In-window idiosyncratic residuals:
     $$\varepsilon_{\text{past}} = R_{\text{sub}} - \mathbf{1}\mu^\top - F_{\text{past}} B^\top = (Z - Z V_K V_K^\top)\,\text{diag}(\sigma).$$
5. **Strictly out-of-sample bar-$t$ residual projection:**
   Using ONLY lagged $(\mu, \sigma, V_K)$ from $[t - W, \dots, t - 1]$ and current bar-$t$ return $r_t$:
   $$z_{t, j} = \begin{cases} (r_{t, j} - \mu_j)/\sigma_j & \text{if } j \text{ valid and } r_{t,j} \text{ finite} \\ 0 & \text{otherwise} \end{cases}, \qquad f_t = V_K^\top z_t,$$
   $$\varepsilon_{t, j} = \sigma_j \left(z_{t, j} - (V_K f_t)_j\right) = (r_{t, j} - \mu_j) - (B f_t)_j \quad (\text{NaN if } r_{t,j} \text{ non-finite}).$$
   Because $(\mu, \sigma, V_K)$ are estimated strictly on bars $< t$, bar $t$'s innovation $\varepsilon_t$ is genuinely out-of-sample and avoids zero-sum endpoint pinning at bar $t$.

### 3.2 Ornstein-Uhlenbeck (OU) AR(1) Estimation (`estimate_ou_params`)

For each eligible coin $j$ at bar $t$, form the causal cumulative idiosyncratic residual process over $[t - W, \dots, t]$ (length $W + 1$):
$$X_{j, \tau} = \sum_{s=t-W}^{\tau} \varepsilon_{j, s}, \qquad \tau = t - W, \dots, t.$$

Model $X$ as a discrete-time realization of the continuous-time Ornstein-Uhlenbeck process:
$$dX_t = \kappa (\mu - X_t)\,dt + \sigma_{\text{ou}}\,dW_t \iff X_n = a + b X_{n-1} + \zeta_n, \quad \zeta_n \sim \mathcal{N}(0, \sigma_\zeta^2),$$
with exact transition mapping over bar spacing $\Delta t = \text{dt\_hours}$:
$$b = e^{-\kappa \Delta t}, \qquad a = \mu (1 - b), \qquad \sigma_\zeta^2 = \sigma_{\text{eq}}^2 (1 - b^2), \qquad \sigma_{\text{eq}}^2 = \frac{\sigma_{\text{ou}}^2}{2\kappa}.$$

Closed-form OLS over all contiguous finite pairs $(x_k, y_k) = (X_{k-1}, X_k)$ ($M \ge \text{min\_obs}$, default `20`):
$$\hat{b} = \frac{\sum (x_k - \bar{x})(y_k - \bar{y})}{\sum (x_k - \bar{x})^2}, \qquad \hat{a} = \bar{y} - \hat{b}\bar{x}, \qquad \hat{\sigma}_\zeta^2 = \frac{1}{M - 2}\sum_{k=1}^M (y_k - \hat{a} - \hat{b}x_k)^2,$$
$$t_{\text{DF}} = \frac{\hat{b} - 1}{\sqrt{\hat{\sigma}_\zeta^2 / \sum (x_k - \bar{x})^2}}.$$

When $10^{-9} < \hat{b} < 1 - 10^{-9}$:
$$\hat{\kappa} = -\frac{\ln(\hat{b})}{\Delta t} \;\; [\text{h}^{-1}], \qquad \hat{\tau}_{1/2} = \frac{\ln(2)}{\hat{\kappa}} \;\; [\text{h}], \qquad \hat{\mu} = \frac{\hat{a}}{1 - \hat{b}}, \qquad \hat{\sigma}_{\text{eq}} = \frac{\hat{\sigma}_\zeta}{\sqrt{1 - \hat{b}^2}},$$
$$s_j(t) = \frac{X_{j, t} - \hat{\mu}}{\hat{\sigma}_{\text{eq}}}.$$

**Strict mean-reversion validity flag (`is_mean_reverting`):**
$$\text{is\_mean\_reverting} = \mathbb{I}\!\left[10^{-9} < \hat{b} < 1 - 10^{-9}\right] \wedge \mathbb{I}\!\left[\tau_{\min} \le \hat{\tau}_{1/2} \le \tau_{\max}\right] \wedge \mathbb{I}\!\left[\hat{\sigma}_{\text{eq}} > 10^{-12}\right]$$
(with defaults $\tau_{\min} = 2.0\text{ h}$ to reject microstructure bounce and $\tau_{\max} = 72.0\text{ h}$ to reject slow/unit-root drift; optional DF gate $t_{\text{DF}} \le t_{\text{crit}}$ supported).

**Entry / Exit Hysteresis Sign Convention:**
- $s_j(t) \ge +\text{entry\_s}$ (`+1.5`): cumulative residual is rich $\implies$ **SHORT** ($\text{side}_j = -1$).
- $s_j(t) \le -\text{entry\_s}$ (`-1.5`): cumulative residual is cheap $\implies$ **LONG** ($\text{side}_j = +1$).
- Active long exits when $s_j(t) \ge -\text{exit\_s}$ (`-0.35`); active short exits when $s_j(t) \le +\text{exit\_s}$ (`+0.35`).
- Any loss of `is_mean_reverting`, missing/delisted price, or optional extreme-divergence stop $|s_j(t)| \ge \text{stop\_s}$ forces immediate exit ($\text{side}_j = 0$).

### 3.3 Engle-Granger Cointegration Screen & CUSUM Structural-Break Filter (`engle_granger_screen`)

For every unordered coin pair $(a, b)$ with at least `min_obs = 60` aligned positive prices on strictly causal history $P_{\le t}$:
1. **Step 1 (Log-price OLS hedge ratio):**
   $$y_k = \ln P_{a, k}, \qquad x_k = \ln P_{b, k}, \qquad \hat{\beta} = \frac{\text{Cov}(x, y)}{\text{Var}(x)}, \qquad \hat{\alpha} = \bar{y} - \hat{\beta}\bar{x}, \qquad \hat{u}_k = y_k - (\hat{\alpha} + \hat{\beta} x_k).$$
2. **Step 2 (Dickey-Fuller / ADF test on residuals $\hat{u}_k$):**
   $$\Delta \hat{u}_k = c + \gamma \hat{u}_{k-1} + \sum_{\ell=1}^{p} \phi_\ell \Delta \hat{u}_{k-\ell} + e_k \quad (\text{default } p = 0), \qquad t_{\text{DF}} = \frac{\hat{\gamma}}{\text{SE}(\hat{\gamma})}.$$
   Stationarity screen: $t_{\text{DF}} \le -2.86$ (5% DF critical threshold).
3. **Step 3 (Xiao-Phillips OLS-Residual HAC-CUSUM structural stability test):**
   On the centered cointegrating residuals $\hat{u}_1, \dots, \hat{u}_T$ (with $\sum \hat{u}_k = 0$), compute the Bartlett-kernel Newey-West long-run variance with deterministic bandwidth $L = \min(\lfloor T/4 \rfloor, \max(2, \lfloor 1.5\,T^{1/3} \rfloor))$:
   $$\hat{\gamma}_\ell = \frac{1}{T}\sum_{t=\ell+1}^{T} \hat{u}_t \hat{u}_{t-\ell}, \qquad \hat{\omega}^2 = \hat{\gamma}_0 + 2\sum_{\ell=1}^{L}\left(1 - \frac{\ell}{L+1}\right)\hat{\gamma}_\ell,$$
   $$W_m = \frac{1}{\hat{\omega}\sqrt{T}} \sum_{k=1}^{m} \hat{u}_k, \qquad \text{CUSUM} = \max_{1 \le m \le T} |W_m|.$$
   Under parameter stability, $W_m$ converges to a standard Brownian bridge whose asymptotic 5% critical value is $1.358$; pairs with $\text{CUSUM} \le 1.36$ are marked `cusum_stable = True`. A structural break in hedge ratio $\beta$ or equilibrium level $\alpha$ creates persistent signed drift in $\hat{u}_k$, driving $\text{CUSUM} \gg 1.36$ and rejecting the broken pair even when a single-bar step jump would otherwise mask AR(1) innovation variance.

### 3.4 Portfolio Construction, Caps & Exact Neutrality-Preserving Turnover Throttling (`generate_stat_arb_weights`)

1. **Inverse-volatility conviction vector:** On active coins ($\text{side}_j \ne 0$) inside the eligible universe $E$ ($M = |E|$):
   $$w^{(0)}_j = \text{side}_j \cdot \frac{\min(|s_j|, 4.0)}{\max(\sigma_j, 10^{-4})}.$$
2. **Factor + Dollar Neutralization with Box & Gross Caps (Dykstra Projection):**
   Build orthonormal basis $Q \in \mathbb{R}^{M \times r}$ with $q_0 = \mathbf{1}_M / \sqrt{M}$ first and orthonormalized lagged PCA loadings $B_K$ thereafter ($K' = \min(K_{\text{eff}}, \max(0, M - 2))$).
   - Project $w_{\text{neut}} = w^{(0)} - Q(Q^\top w^{(0)})$ and scale to target gross $G_{\text{target}} = \min(G_{\max},\; 2 \cdot N_{\text{active}} \cdot c_{\max})$.
   - Run Dykstra's alternating projection onto $\mathcal{C}_1 = \{Q^\top w = 0\}$ and $\mathcal{C}_2 = \{|w_j| \le c_{\max}\}$, followed by a final exact nullspace projection $w \leftarrow w - Q(Q^\top w)$ and scalar feasibility clamp $\lambda = \min(1,\; c_{\max}/\max|w|,\; G_{\max}/\|w\|_1)$.
   - Because scalar scaling preserves $Q^\top(\lambda w) = 0$ identically, every output bar **provably satisfies**:
     $$\left|\sum_j w_j\right| < 10^{-12} \ll 10^{-9}, \qquad \|B_K^\top w\|_\infty < 10^{-10}, \qquad \max_j |w_j| \le c_{\max}, \qquad \sum_j |w_j| \le G_{\max}.$$
   - Default risk caps follow APEX mainnet pilot guardrails (`docs/GROUND_TRUTH.md` §4): `gross_cap = 2.0`, `max_coin_weight = 0.05`.
3. **Turnover Throttling (`min_trade_delta = 0.005`):**
   - If the prior held portfolio $w_{\text{prev}}$ is feasible on $E$ and $\max_j |w_{\text{target}, j} - w_{\text{prev}, j}| < \text{min\_trade\_delta}$ (with no delisted/ineligible positions to close): hold $w = w_{\text{prev}}$ with **zero turnover**.
   - Otherwise, partition $E$ into the trading set $F = \{j \in E : |w_{\text{target}, j} - w_{\text{prev}, j}| \ge \text{min\_trade\_delta} \text{ or } (w_{\text{target}, j} = 0 \wedge w_{\text{prev}, j} \ne 0)\}$ and frozen set $H = E \setminus F$ ($w_j = w_{\text{prev}, j}$ unchanged).
   - Project $w_F$ onto the exact capped-sum hyperplane $\sum_{j \in F} w_j = -\sum_{j \in H} w_{\text{prev}, j}$, $|w_j| \le c_{\max}$ via exact KKT bisection. If feasible within gross cap $G_{\max}$, frozen coins in $H$ incur literally zero trade while global dollar neutrality holds to $< 10^{-14}$; otherwise fall back to exact neutral convex target $w_{\text{target}}$.

### 3.5 Execution Realism, Funding & Diagnostics (`simulate_stat_arb`)

Per `docs/GROUND_TRUTH.md` §1.1 (Hyperliquid base tier; note base fees are marked unverified in `venue_profiles.py` and must be confirmed before live use):
- **Fee tiers:** `taker_fee_bp = 4.5` bp, `maker_fee_bp = 1.5` bp. Blended fee: $\text{fee\_bp} = (1 - m_{\text{maker}})\cdot 4.5 + m_{\text{maker}}\cdot 1.5$ (default `maker_ratio = 0.0`, 100% conservative IOC taker).
- **Bid/ask half-spread crossing:** `half_spread_bp = 2.0` bp per side (top-10 liquid HL perps; set `6.0` bp for mid/small-cap stress).
- **One-way cost rate:** $\text{cost\_bp} = (\text{fee\_bp} + \text{half\_spread\_bp}) \cdot \text{cost\_mult}$ (`6.5 bp` one-way / `13.0 bp` round-trip at default taker + half-spread; `cost_mult = 2.0` for double-cost stress).
- **Hourly funding accrual (`GROUND_TRUTH.md` §1.1 sign convention):** Positive rate means longs pay and shorts receive:
  $$\text{funding\_pnl}_{t+1} = -\sum_{j=1}^N h_{t+1, j} \, f_{t+1, j}.$$
- **Delisting forced-close penalty:** If $h_{t+1, j} \ne 0$ when $P_{t+1, j}$ is missing or $\le 0$, charge `delist_penalty_bp = 100.0` bp on $|h_{t+1, j}|$ and flatten.
- **Statistical scepticism metrics (`GROUND_TRUTH.md` §5, §6.3):** Computed on post-warmup bars (`t > lookback`) with zero external dependencies beyond stdlib + numpy:
  - Net & gross annualized Sharpe ($\sqrt{8760/\Delta t}$), Sortino, CAGR, Max Drawdown, Calmar, Profit Factor, Turnover.
  - Probabilistic Sharpe Ratio (PSR) and firm-wide Deflated Sharpe Ratio (DSR, Bailey & López de Prado 2014) using `n_trials = 320` (`apex/trials.py`) and cross-trial annualized Sharpe SD `FIRM_SR_SD = 0.91` (`GROUND_TRUTH.md` §5).
  - Purged chronological walk-forward fold diagnostics (`wf_folds = 4`, `wf_embargo_bars = 24`) reporting per-fold Sharpe, return, max drawdown, and positive-fold fraction.

---

## 4. State Transitions, Failure Modes & Live Safety Notes (`GROUND_TRUTH.md` §0.3)

Although `stat_arb_pca.py` is strictly offline and places no orders, any future live runner consuming its pure target weights MUST preserve:
1. **Crash / disconnect invariants:** Durable atomic target writes (`fsutil.write_durable`), deterministic hourly `_cloid` ids (`sha256(cycle|coin|leg)[:32]`), exchange position reconciliation before sizing, and reductions never blocked by `OrderGate` or `HALT`.
2. **Stale / torn data handling:** Stale bars (`age > max_data_age_h`), missing coins, or fewer than `min_assets` finite coins cleanly degrade to `0.0` weights (flat/reduce-only) rather than NaN propagation or unhedged single-leg exposure.
3. **Partial-fill / leg-risk protection:** If an opening leg rejects (`iocCancelRejected`, `perpMaxPositionRejected`, `oracleRejected`), the runner must re-check net dollar and factor imbalance rather than blindly retrying an unhedged basket.

### Honest Strategy Failure Modes (Stated Pre-Run)

1. **Regime-shift cointegration breakdown:** Token-specific fundamental shocks (protocol hacks, sudden unlocks, SEC/exchange delistings, governance exploits) convert stationary residuals into permanent random-walk or step-function losses. OU half-life caps and CUSUM react with lag after part of the move has occurred.
2. **Crowding & latency decay:** Eigenportfolio stat-arb is widely run by institutional crypto desks; alpha on BTC/ETH/SOL/HYPE may already decay inside sub-minute horizons faster than 1-hour close bars can capture after 13 bp round-trip taker friction.
3. **Listing & delisting survivorship bias:** Evaluating on a retrospective list of today's liquid perpetuals inflates mean-reversion Sharpe by hiding tokens that drifted monotonically to delisting (`docs/GROUND_TRUTH.md` §6.1). Real historical runs must use strictly point-in-time liquid universes with delisting penalties.
4. **Finite-sample Kendall / Hurwicz bias in AR(1):** On short lookbacks ($W = 168$), OLS $\hat{b}$ is biased downward by $\sim 5.3 / W$, which can allow pure random walks to pass naive half-life filters unless combined with Dickey-Fuller / Engle-Granger significance and walk-forward validation.
5. **Adverse funding carry bleed:** A shorted rich residual with deeply negative funding (or longed cheap residual with extreme positive funding) can bleed hourly funding faster than mean reversion converges.
6. **Thin-book tail slippage:** Mid/small-cap perpetuals often experience 10–40 bp real crossing costs during volatility spikes, far above the 2 bp top-10 half-spread assumption.

---

## 5. Pre-Registered Acceptance Bars, Controls & Kill Criteria (`GROUND_TRUTH.md` §5)

### Data Splits (Locked Before Any Real-Data Run)
- **Development set:** Point-in-time liquid Hyperliquid/Binance hourly perp record strictly prior to holdout cutoff (e.g., through `2025-06-30` for HL bulk / `2024-12-31` for Binance long archive).
- **Holdout set (opened ONCE only after development passes all bars):** Recorded via `apex/validation/holdout.open_once` before first read.

### Mandatory Controls
1. **Lookahead Shuffling Test (`GROUND_TRUTH.md` §0.6 / §6.5):** Scramble all prices/returns strictly after cutoff $t_0$; `generate_stat_arb_weights` MUST match bit-for-bit (`np.testing.assert_array_equal`) for every bar $\le t_0$.
2. **Shuffled-Label / Random-Side Control:** 20 seeded random-side runs through the exact same neutrality, cap, and turnover throttling pipeline must achieve mean net Sharpe $\le 0.0$.

### Promotion Gates (ALL Required on Real Data)
- **Development bar:**
  - Net annualized Sharpe $> 0.75$ at baseline Hyperliquid taker + half-spread costs (`6.5 bp` one-way).
  - Net Sharpe $> 0.0$ under **one-bar-late stress** (`signal_lag = 1`).
  - Net Sharpe $> 0.0$ under **double-cost stress** (`cost_mult = 2.0`).
  - Portfolio gates (`PORTFOLIO_GATES`): Profit Factor $> 1.2$, PSR $> 0.95$, firm-wide DSR $> 0.90$ (against `REGISTRY_TRIALS`, `FIRM_SR_SD = 0.91`), max drawdown $< 25\%$, $\ge 100$ round-trip rebalances.
  - Purged walk-forward stability: positive net Sharpe in $\ge 75\%$ of OOS folds.
- **Holdout bar (single opening):** Net Sharpe $> 0.50$, positive under one-bar-late and double-cost stresses.

### Explicit Pre-Registration Kill Criteria (Immediate Retirement)
Retire the strategy without parameter-fishing re-runs if ANY of the following occur:
1. Any non-zero discrepancy on the lookahead shuffling test (integrity defect — block immediately).
2. Development net Sharpe $\le 0.75$ OR double-cost net Sharpe $\le 0.0$ OR one-bar-late net Sharpe $\le 0.0$.
3. Firm-wide DSR $\le 0.90$ or holdout net Sharpe $\le 0.50$ on the single holdout opening.
4. Forward paper shadow exhibits trailing 30-day realized slippage $> 2\times$ modelled half-spread, drawdown $\ge 10\%$ (mainnet pilot hard stop), or realized net Sharpe $< 0.0$ over 60+ live paper days.
