# DRAFT Pre-Registration Spec: Regime-Switching Meta-Allocator & Multi-Sleeve Portfolio Combiner (`regime_meta_allocator`)

**Status:** DRAFT pre-registration mathematical specification only. **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged; zero runs on live or archival market data; zero live order paths; strictly offline research & portfolio-allocation engine.

- **Implementation target:** [`apex/strategies/regime_meta_allocator.py`](../../apex/strategies/regime_meta_allocator.py) (pure Python stdlib + `numpy`/`pandas` only; zero I/O; zero network; JSON-safe outputs).
- **Verification suite:** [`tests/test_regime_meta_allocator.py`](../../tests/test_regime_meta_allocator.py).
- **Constitutional basis:** `docs/GROUND_TRUTH.md` §0 (Domain boundaries, Determinism, Causal invariants), §4 (Risk limits in force — 10% pilot drawdown cap), §5 (Research discipline & gates), §6 (Quant engineering mandates — math spec first, lookahead shuffling test, statistical skepticism, pure signal separation).

---

## 0. Domain, Timestamp & Causality Contracts

1. **Bar labeling & strict closed-bar causality:**
   - Every bar $t \in \{0, 1, \dots, T-1\}$ is labelled by its naive UTC open timestamp and closes at $t + \Delta t$.
   - All regime features, probabilities, covariance/correlation estimates, exponential-weight scores, drawdown states, and target sleeve weights $w_t \in \mathbb{R}^K$ computed at bar $t$ depend **strictly** on observations at indices $s \le t$ (`btc_returns[0..t]` and `sleeve_returns[0..t]`).
   - No future peeking, no full-sample normalization, no backward-fill (`bfill`), no non-causal filtering, and no full-index parameter inference.
2. **Execution lag (`weights(t)` vs `sleeve_returns(t+1)`):**
   - Weights $w_t$ decided at the close of bar $t$ are held over bar $t+1$ and earn sleeve returns $R_{t+1} \in \mathbb{R}^K$.
   - Held weight vector on bar $t$ is $w^{\text{held}}_t = w_{t-1}$ for $t \ge 1$ and $w^{\text{held}}_0 = \mathbf{0}$.
3. **Units & sign conventions:**
   - All returns ($r_t^{\text{mkt}}, R_{i,t}$) are simple per-bar fractional returns (e.g., `+0.01` = `+1%`).
   - Sleeve weights $w_{i,t} \ge 0$ represent capital allocation fractions to sleeve $i$; total gross sleeve allocation is $G_t = \sum_{i=1}^K |w_{i,t}| = \sum_{i=1}^K w_{i,t} \in [0, W_{\max}^{\text{gross}}]$.
   - Annualization factor $P_{\text{ann}}$ defaults to `8760.0` (24/7 hourly crypto bars, consistent with `realized_vol_window=24`, `trend_window=72`), or is auto-inferred solely from the initial bar spacing `index[1] - index[0]` when a `DatetimeIndex` is supplied (using only indices `0` and `1` to guarantee strict causality), or explicitly overridden via `config.periods_per_year`.
4. **Determinism & JSON-safety:**
   - Pure deterministic functions: identical inputs produce bit-for-bit identical outputs.
   - All summary/simulation outputs are strictly JSON-serializable (`json.dumps(..., allow_nan=False)` succeeds with zero `NaN`, `Inf`, or NumPy scalar leakage).

---

## 1. Strictly Causal 4-State Online Market Regime Classifier

Function: `classify_market_regime_causal(btc_returns, realized_vol_window=24, trend_window=72, stress_vol_z=2.0)`

### 1.1 Regime State Space
The classifier maps the causal history $r_{0..t}$ of market returns (e.g., BTC perpetual returns) to a probability simplex vector $p_t \in \Delta^3$ ($\sum_{r \in \mathcal{R}} p_t(r) = 1$, $p_t(r) \ge 0$) and discrete label $\hat{r}_t = \arg\max_{r \in \mathcal{R}} p_t(r)$ over four economically distinct crypto market states:

$$\mathcal{R} = \big\{\texttt{CALM\_CARRY},\; \texttt{TRENDING\_MOMENTUM},\; \texttt{STRESS\_LIQUIDATION},\; \texttt{CHOPPY\_MEAN\_REVERT}\big\}.$$

Deterministic tie-break order: `("CALM_CARRY", "TRENDING_MOMENTUM", "CHOPPY_MEAN_REVERT", "STRESS_LIQUIDATION")`.

### 1.2 Dimensionless Strictly Causal Features at Bar $t$

Let $r_s$ be sanitized finite market returns (non-finite values mapped causally to `0.0`), $W_v = \text{realized\_vol\_window} \ge 2$, $W_{\text{tr}} = \text{trend\_window} \ge 2$, $W_{\text{fast}} = \max(4, \lfloor W_v / 3 \rfloor)$, and baseline window $W_{\text{base}} = \max(24 W_v, 576)$ (overridable via `vol_baseline_window`).

1. **Realized Volatility ($\sigma_t$ & $\sigma^{\text{fast}}_t$):**
   $$\sigma_t = \operatorname{sd}_{ddof=1}\!\big(r_{\max(0, t-W_v+1) .. t}\big), \qquad \sigma^{\text{fast}}_t = \operatorname{sd}_{ddof=1}\!\big(r_{\max(0, t-W_{\text{fast}}+1) .. t}\big).$$
   For $t < 2$, $\sigma_t = 0$.

2. **Robust Causal Volatility Z-Score ($z^{\text{vol}}_t$):**
   Using strictly prior volatility observations $V_{t} = \{\sigma_s : \max(0, t - W_{\text{base}}) \le s \le t - 1\}$ (excluding $\sigma_t$ so current shocks never self-contaminate their baseline), once $|V_t| \ge \min(W_v, 12)$:
   $$\mu^{\text{vol}}_t = \operatorname{median}(V_t), \qquad \operatorname{MAD}_t = \operatorname{median}\!\big(|V_t - \mu^{\text{vol}}_t|\big),$$
   $$s^{\text{vol}}_t = \max\!\big(1.4826 \cdot \operatorname{MAD}_t,\; 0.25 \cdot \mu^{\text{vol}}_t,\; 10^{-8}\big), \qquad z^{\text{vol}}_t = \frac{\sigma_t - \mu^{\text{vol}}_t}{s^{\text{vol}}_t}.$$
   The $0.25 \cdot \mu^{\text{vol}}_t$ scale floor reflects the finite-sample standard error of sample standard deviation ($\approx \sigma / \sqrt{2(W_v - 1)}$), preventing false stress alarms during quiet constant-vol regimes while median/MAD anchors the baseline against prolonged crises.
   Before warmup completes (or if $\mu^{\text{vol}}_t \le 10^{-10}$), $z^{\text{vol}}_t = 0$.

3. **Fast Shock, Variance-Ratio Bounce Adjustment & Rolling Market Drawdown Stress ($S^{\text{stress}}_t$):**
   Maintain causal market equity $P_t = \prod_{s=0}^t (1 + \operatorname{clip}(r_s, -0.95, 10.0))$ and rolling peak $P^{\text{peak}}_t = \max_{s \in [\max(0, t-W_{\text{tr}}+1), t]} P_s$:
   $$\text{DD}^{\text{mkt}}_t = \max\!\left(0,\; 1 - \frac{P_t}{P^{\text{peak}}_t}\right), \qquad z^{\text{dd}}_t = \frac{\text{DD}^{\text{mkt}}_t}{\max\!\big(\mu^{\text{vol}}_t \sqrt{W_v},\; 10^{-6}\big)}.$$
   To distinguish genuine multi-bar liquidation stress from Roll-bounce mean-reverting whipsaw (where negative lag-1 autocorrelation inflates 1-bar std while multi-bar variance stays low), scale stress volatility by the causal variance-ratio factor $\phi^{\text{vr}}_t = \sqrt{\operatorname{clip}(\text{VR}_t(q),\, 0.25,\, 1.0)}$ (which equals $1.0$ during i.i.d. vol spikes and crashes, attenuates moderate whipsaw bounce, and retains a $0.5\times$ floor so extreme whipsaw crashes still trigger `STRESS_LIQUIDATION`):
   $$z^{\text{vol,eff}}_t = \frac{\sigma_t \phi^{\text{vr}}_t - \mu^{\text{vol}}_t}{s^{\text{vol}}_t}, \qquad z^{\text{fast}}_t = 0.85 \cdot \frac{\sigma^{\text{fast}}_t \phi^{\text{vr}}_t - \mu^{\text{vol}}_t}{\max\!\big(s^{\text{vol}}_t,\; 0.35 \cdot \mu^{\text{vol}}_t,\; 10^{-8}\big)}.$$
   Composite stress score (directly compared against `stress_vol_z` $= \theta_s$):
   $$S^{\text{stress}}_t = \operatorname{clip}\!\Big(\max(z^{\text{vol,eff}}_t, z^{\text{fast}}_t) + 0.35 \cdot \max(0, z^{\text{dd}}_t - 2.5),\; -3.0,\; 10.0\Big).$$

4. **Trend Strength & Efficiency Ratio ($T_t$, $\text{ER}_t$):**
   Over window $I_t = [\max(0, t - W_{\text{tr}} + 1),\, t]$ of length $n_t = |I_t|$ (active once $n_t \ge \min(W_{\text{tr}}, 8)$):
   $$T^{\text{signed}}_t = \frac{\sum_{s \in I_t} r_s}{\max\!\big(\operatorname{sd}_{ddof=1}(r_{I_t}) \sqrt{n_t},\; 10^{-12}\big)}, \qquad T_t = \operatorname{clip}(|T^{\text{signed}}_t|,\; 0.0,\; 8.0),$$
   $$\text{ER}_t = \frac{\left|\sum_{s \in I_t} r_s\right|}{\max\!\big(\sum_{s \in I_t} |r_s|,\; 10^{-12}\big)} \in [0, 1], \qquad e_t = \operatorname{clip}\!\big(\text{ER}_t \sqrt{n_t},\; 0.0,\; 6.0\big).$$
   Under a zero-drift random walk, $T_t \sim |\mathcal{N}(0, 1)|$ and $e_t \approx 1.0$; under a persistent trend, $T_t \gg 1.75$ and $e_t \gg 1.4$.

5. **Variance-Ratio Choppiness ($c_t$):**
   Let $q = \min(4, \max(2, \lfloor n_t / 4 \rfloor))$ and $r^{(q)}_s = \sum_{j=0}^{q-1} r_{s-j}$ be overlapping $q$-bar sums inside $I_t$. The causal variance ratio and choppiness index are:
   $$\text{VR}_t(q) = \frac{\operatorname{Var}(r^{(q)}_{I_t})}{q \cdot \operatorname{Var}(r_{I_t})}, \qquad c_t = \operatorname{clip}\!\big(1.0 - \text{VR}_t(q),\; -1.0,\; 1.0\big).$$
   Under mean-reverting whipsaw ($\rho_1 < 0$), $\text{VR}_t < 1 \implies c_t > 0.25$; under random walk, $c_t \approx 0$; under trending autocorrelation, $c_t < 0$.

### 1.3 Softmax Calibration & Causal Markov Smoothing

Let $z_v = \operatorname{clip}(z^{\text{vol}}_t, -3.0, 8.0)$ and $\theta_s = \text{stress\_vol\_z}$. The four regime logits are:

$$\begin{aligned}
\ell_{\text{stress}, t} &= 2.6 \cdot (S^{\text{stress}}_t - \theta_s) + 0.5 \cdot \max(0,\; z^{\text{dd}}_t - 2.0), \\
\ell_{\text{trend}, t}  &= 1.8 \cdot (T_t - 1.75) + 0.7 \cdot (e_t - 1.4) - 1.6 \cdot \max(0,\; S^{\text{stress}}_t - \theta_s), \\
\ell_{\text{choppy}, t} &= 1.6 \cdot \max(0,\; z_v - 0.55) + 2.4 \cdot \max(0,\; c_t - 0.15) - 1.4 \cdot \max(0,\; T_t - 1.5) - 1.6 \cdot \max(0,\; S^{\text{stress}}_t - \theta_s) - 0.25, \\
\ell_{\text{calm}, t}   &= 1.2 - 1.2 \cdot \max(0,\; z_v - 0.50) - 1.2 \cdot \max(0,\; T_t - 1.5) - 1.8 \cdot \max(0,\; c_t - 0.20) - 1.6 \cdot \max(0,\; S^{\text{stress}}_t - \theta_s).
\end{aligned}$$

Instantaneous probabilities via numerically stabilized softmax:
$$p^{\text{raw}}_t(r) = \frac{\exp(\ell_{r,t} - \max_{r'} \ell_{r',t})}{\sum_{r' \in \mathcal{R}} \exp(\ell_{r',t} - \max_{r''} \ell_{r'',t})}.$$

Causal Markov probability smoothing ($\alpha_p \in (0, 1]$, default `0.35`):
$$p_0 = p^{\text{raw}}_0, \qquad \tilde{p}_t = \alpha_p \, p^{\text{raw}}_t + (1 - \alpha_p)\, p_{t-1}, \qquad p_t(r) = \frac{\tilde{p}_t(r)}{\sum_{r'} \tilde{p}_t(r')}.$$

Every bar $t$ satisfies $p_t(r) \ge 0$ and $\sum_{r \in \mathcal{R}} p_t(r) = 1.0$.

---

## 2. Pre-Registered Sleeve Priors, Online Exponential-Weights & Bayesian Shrinkage

### 2.1 Pre-Registered APEX Sleeve-Archetype Regime Tilt Matrix

Given $K$ sleeves with user-supplied (or uniform $1/K$) base prior $w^{(0)} \in \Delta^{K-1}$, each sleeve $i$ receives pre-registered positive regime tilts $M_{r, i} > 0$:

| APEX Sleeve Archetype | Matched Keywords (priority order) | `CALM_CARRY` | `TRENDING_MOMENTUM` | `STRESS_LIQUIDATION` | `CHOPPY_MEAN_REVERT` |
|---|---|---:|---:|---:|---:|
| Liquidation Cascade / Tail | `liquidation`, `cascade`, `tail` | `0.50` | `0.85` | `2.10` | `0.75` |
| Vol Dispersion / VRP | `vol_disp`, `dispersion`, `vrp`, `vol_tail` | `1.10` | `0.90` | `1.75` | `1.15` |
| Stat-Arb PCA / Mean-Revert | `stat_arb`, `statarb`, `pca`, `mean_revert`, `fade` | `1.10` | `0.60` | `0.75` | `1.85` |
| Cross-Venue Arb | `cross_venue`, `xvenue`, `arb` | `1.20` | `1.05` | `1.45` | `1.20` |
| Microstructure OFI / VPIN | `ofi`, `vpin`, `microstructure`, `maker` | `1.15` | `0.85` | `0.90` | `1.65` |
| Basis Term-Structure | `basis`, `term_structure` | `1.65` | `1.05` | `0.40` | `0.95` |
| Carry / Funding | `carry`, `funding` | `1.80` | `1.00` | `0.30` | `0.90` |
| XS-ML / Trend Momentum | `xs_ml`, `momentum`, `trend`, `ml` | `0.90` | `1.90` | `0.50` | `0.55` |
| Generic / Unmatched | *(fallback)* | `1.00` | `1.00` | `1.00` | `1.00` |

Explicit overrides supplied via `config.regime_prior_tilts` supersede table defaults, and setting `use_archetype_tilts=False` sets $M_{r,i} = 1.0$ for all sleeves.

Per-regime normalized prior and probability-weighted regime prior at bar $t$:
$$w^{\text{prior}}_{r, i} = \frac{w^{(0)}_i M_{r, i}}{\sum_j w^{(0)}_j M_{r, j}}, \qquad w^{\text{reg-prior}}_{i, t} = \sum_{r \in \mathcal{R}} p_t(r) \, w^{\text{prior}}_{r, i}.$$

### 2.2 Strictly Causal Online Regime-Conditional Exponential-Weights (Hedge) + Bayesian Shrinkage

To adapt online without overfitting short noisy windows (and to discover regime specialization even for anonymous sleeves), we update sufficient statistics at bar $t \ge 1$ using **strictly prior** regime probabilities $p_{t-1}(r)$ and prior causal sleeve volatility $\hat{\sigma}_{i, t-1}$ against realized sleeve return $R_{i, t}$:

$$\tilde{z}_{i, t} = \operatorname{clip}\!\left(\frac{R_{i, t}}{\max(\hat{\sigma}_{i, t-1},\; \sigma_{\min})},\; -3.0,\; +3.0\right).$$

1. **Regime-conditional empirical-Bayes score:**
   $$N_{r, t} = \delta_{\text{reg}} N_{r, t-1} + p_{t-1}(r), \qquad S_{r, i, t} = \delta_{\text{reg}} S_{r, i, t-1} + p_{t-1}(r)\, \tilde{z}_{i, t}, \qquad \hat{\mu}_{r, i, t} = \frac{S_{r, i, t}}{N_{r, t} + \tau_{\text{reg}}}.$$
   Unvisited regimes ($N_{r,t}=0$) shrink identically to $\hat{\mu}_{r,i,t}=0$ (pure prior).

2. **Global EWMA Hedge score:**
   $$H_{i, t} = \delta_{\text{ew}} H_{i, t-1} + (1 - \delta_{\text{ew}})\, \tilde{z}_{i, t}, \qquad \omega_t = \frac{t}{t + \tau_{\text{ew}}}.$$

3. **Combined exponential-weights posterior & Bayesian prior shrinkage ($\lambda_{\text{shrink}} \in [0, 1]$):**
   $$\text{score}_{i, t} = \operatorname{clip}\!\left(\sum_{r \in \mathcal{R}} p_t(r)\,\hat{\mu}_{r, i, t} + \alpha_{\text{ew}}\,\omega_t\, H_{i, t},\; -2.0,\; 2.0\right),$$
   $$w^{\text{ew}}_{i, t} = \frac{w^{\text{reg-prior}}_{i, t} \exp(\eta \, \text{score}_{i, t})}{\sum_j w^{\text{reg-prior}}_{j, t} \exp(\eta \, \text{score}_{j, t})},$$
   $$w^{\text{bayes}}_{i, t} = \lambda_{\text{shrink}} \, w^{\text{reg-prior}}_{i, t} + (1 - \lambda_{\text{shrink}}) \, w^{\text{ew}}_{i, t}.$$

---

## 3. Drawdown-Aware Inverse-Volatility Risk Parity

Using trailing sleeve returns $R_{\max(0, t-W_{\text{vol}}+1)..t}$:
- Causal per-sleeve volatility $\hat{\sigma}_{i, t} = \max(\operatorname{sd}_{ddof=1}(R_{i, \text{win}}),\; \sigma_{\min})$ (set to equal unity during warmup $t < W_{\text{vol,min}} - 1$).
- Causal per-sleeve rolling equity $E_{i,t} = \prod_{s=0}^t (1 + \operatorname{clip}(R_{i,s}, -0.95, 10.0))$ and rolling drawdown $\text{DD}_{i,t} = 1 - E_{i,t} / \max_{s \in [\max(0, t-W_{\text{sdd}}+1), t]} E_{i,s}$.
- Sleeve drawdown penalty $d_{i,t} = \exp(-\lambda_{\text{sdd}} \cdot \text{DD}_{i,t}) \in (0, 1]$.
- Drawdown-aware inverse-vol risk parity distribution:
  $$w^{\text{rp}}_{i, t} = \frac{d_{i,t} / \hat{\sigma}_{i,t}}{\sum_j d_{j,t} / \hat{\sigma}_{j,t}}.$$
- Multiplicative Bayesian risk-budgeting blend ($\beta_{\text{rp}} \in [0, 1]$):
  $$w^{\text{comb}}_{i, t} = \frac{w^{\text{bayes}}_{i, t} \cdot (w^{\text{rp}}_{i, t})^{\beta_{\text{rp}}}}{\sum_j w^{\text{bayes}}_{j, t} \cdot (w^{\text{rp}}_{j, t})^{\beta_{\text{rp}}}}.$$
  Note: disabled sleeves with $w^{\text{bayes}}_{i,t} = 0$ remain identically $0$.

---

## 4. Cross-Sleeve Correlation-Spike Diversification Guard

Over causal trailing window $W_{\text{corr}}$ (active once $t \ge W_{\text{corr,min}} - 1$ and $K \ge 2$), compute the sample correlation matrix $\hat{C}_t$ (with undefined zero-variance pairs set to `0.0`) and average off-diagonal pairwise correlation:

$$\bar{\rho}_t = \frac{2}{K(K-1)} \sum_{1 \le i < j \le K} \hat{C}_{i,j,t}.$$

Linearly damped diversification guard multiplier $g^{\text{corr}}_t \in [g^{\text{corr}}_{\min}, 1.0]$ with $\rho_{\text{thresh}} < \rho_{\text{ceil}}$ (defaults `0.45`, `0.90`, `0.35`):

$$g^{\text{corr}}_t = \begin{cases}
1.0, & \bar{\rho}_t \le \rho_{\text{thresh}}, \\[6pt]
1.0 - (1.0 - g^{\text{corr}}_{\min}) \cdot \dfrac{\bar{\rho}_t - \rho_{\text{thresh}}}{\rho_{\text{ceil}} - \rho_{\text{thresh}}}, & \rho_{\text{thresh}} < \bar{\rho}_t < \rho_{\text{ceil}}, \\[8pt]
g^{\text{corr}}_{\min}, & \bar{\rho}_t \ge \rho_{\text{ceil}}.
\end{cases}$$

When orthogonal sleeves collapse toward $\bar{\rho}_t \to 1.0$ (systemic liquidity/liquidation event), gross exposure automatically contracts toward $g^{\text{corr}}_{\min}$.

---

## 5. Ex-Ante Volatility Targeting & Smooth Drawdown De-Risking Ladder

### 5.1 Ex-Ante Volatility Targeting & Regime Gross Scale
With shrunk causal covariance matrix $\hat{\Sigma}_t = (1 - \alpha_{\text{cov}}) S_t + \alpha_{\text{cov}} \operatorname{diag}(S_t)$:
$$\hat{\sigma}^{\text{port}}_{\text{ann}, t} = \sqrt{\max\!\big((w^{\text{comb}}_t)^\top \hat{\Sigma}_t w^{\text{comb}}_t,\; 0\big) \cdot P_{\text{ann}}},$$
$$g^{\text{vol}}_t = \operatorname{clip}\!\left(\frac{\sigma_{\text{target}}}{\hat{\sigma}^{\text{port}}_{\text{ann}, t}},\; g^{\text{vol}}_{\min},\; g^{\text{vol}}_{\max}\right) \quad (\text{or } 1.0 \text{ during warmup / zero-vol}).$$

Regime gross risk multiplier $g^{\text{reg}}_t = \sum_{r \in \mathcal{R}} p_t(r)\, g^{\text{reg}}_r$ (defaults: `CALM_CARRY: 1.00`, `TRENDING_MOMENTUM: 1.00`, `CHOPPY_MEAN_REVERT: 0.85`, `STRESS_LIQUIDATION: 0.55`).

Base risk-budgeted gross exposure (capped at `max_gross` *before* applying correlation and drawdown risk-reduction multipliers so defensive risk guards are never masked by cap clipping):
$$G^{\text{base}}_t = \min\!\big(W_{\max}^{\text{gross}},\; g^{\text{vol}}_t \cdot g^{\text{reg}}_t\big).$$

### 5.2 Smooth Causal Drawdown De-Risking Ladder
Inside the causal allocation loop, at bar $t \ge 1$ (strictly *before* choosing $w_t$), realize the exact lagged portfolio return from previously decided weights $w_{t-1}$:
$$r^{\text{net}}_t = \sum_{i=1}^K w_{i, t-1} R_{i, t} - \text{turn}_t \cdot (\text{cost\_bp} \times 10^{-4}), \qquad E^{\text{port}}_t = \max\!\big(10^{-12},\; E^{\text{port}}_{t-1}(1 + r^{\text{net}}_t)\big),$$
where $\text{turn}_1 = \sum_i |w_{i,0}|$ and $\text{turn}_t = \sum_i |w_{i,t-1} - w_{i,t-2}|$ for $t \ge 2$.

Rolling (or all-time when `dd_window=None`) peak and drawdown:
$$P^{\text{port}}_t = \max_{s \in [\max(0, t - W_{\text{dd}} + 1),\, t]} E^{\text{port}}_s, \qquad \text{DD}^{\text{port}}_t = \max\!\left(0,\; 1 - \frac{E^{\text{port}}_t}{P^{\text{port}}_t}\right).$$

$C^1$-smooth cosine de-risking ladder ($\text{dd}_{\text{start}} = 3\%$, $\text{dd}_{\text{hard}} = 10\%$ aligned with APEX mainnet pilot `GROUND_TRUTH.md §4`, defensive floor $f_{\text{dd}} = 0.15$):
$$u_t = \operatorname{clip}\!\left(\frac{\text{DD}^{\text{port}}_t - \text{dd}_{\text{start}}}{\text{dd}_{\text{hard}} - \text{dd}_{\text{start}}},\; 0.0,\; 1.0\right), \qquad g^{\text{dd}}_t = f_{\text{dd}} + (1 - f_{\text{dd}}) \cdot \frac{1 + \cos(\pi u_t)}{2}.$$

Final target gross exposure:
$$G^{\text{target}}_t = G^{\text{base}}_t \cdot g^{\text{corr}}_t \cdot g^{\text{dd}}_t \in [0,\; W_{\max}^{\text{gross}}].$$

Because $f_{\text{dd}} > 0$ (defensive participation floor) and the ladder is smooth and reversible, once sleeves recover and equity climbs back above the hard-DD threshold, $g^{\text{dd}}_t$ ramps smoothly back toward $1.0$ without abrupt leverage jumps (further paced by the turnover cap).

---

## 6. Hard Constraint Projection & Turnover Cap Invariant

Feasible polytope at every bar $t$:
$$\mathcal{C} = \left\{w \in \mathbb{R}^K \;:\; w_{\min} \le w_i \le w_{\max}\;\forall i,\quad 0 \le \sum_{i=1}^K w_i \le W_{\max}^{\text{gross}}\right\}.$$

1. **Exact Water-Filling Projection:** Target weights $G^{\text{target}}_t w^{\text{comb}}_t$ are projected onto $\mathcal{C}$ with achievable gross budget $G^*_t = \operatorname{clip}(G^{\text{target}}_t, K w_{\min}, \min(W_{\max}^{\text{gross}}, K w_{\max}))$ via iterative cap freezing and proportional redistribution (converging in $\le K$ steps), yielding $w^{\text{proj}}_t \in \mathcal{C}$.
2. **Smooth Rebalance Turnover Cap ($t \ge 1$):**
   Let $\Delta_t = w^{\text{proj}}_t - w_{t-1}$ and $L_1 = \sum_{i=1}^K |\Delta_{i,t}|$.
   - Optional causal no-trade band (`no_trade_band`, default `0.0`): hold $w_{i,t-1}$ when $|\Delta_{i,t}| \le b$ and $w^{\text{proj}}_{i,t} > 0$.
   - If $L_1 > \tau_{\max}$ (`max_turnover_per_bar`, default `0.35`):
     $$w_t = w_{t-1} + \frac{\tau_{\max}}{L_1} \big(w^{\text{proj}}_t - w_{t-1}\big) = \left(1 - \frac{\tau_{\max}}{L_1}\right) w_{t-1} + \frac{\tau_{\max}}{L_1} w^{\text{proj}}_t.$$
   - **Invariant Proof:** Since $\mathcal{C}$ is convex, $w_{t-1} \in \mathcal{C}$, $w^{\text{proj}}_t \in \mathcal{C}$, and $\alpha_t = \tau_{\max}/L_1 \in (0, 1)$, the resulting vector $w_t$ is guaranteed to satisfy $w_t \in \mathcal{C}$ AND $\sum_i |w_{i,t} - w_{i,t-1}| \le \tau_{\max}$ on every bar $t \ge 1$.

---

## 7. Lagged Execution, Rebalance Cost Accounting & Evaluation (`simulate_meta_portfolio`)

1. **Lagged return & exact rebalance cost:**
   - $w^{\text{held}}_0 = \mathbf{0}$, $w^{\text{held}}_t = w_{t-1}$ for $t \ge 1$.
   - $\text{gross\_ret}_t = (w^{\text{held}}_t)^\top R_t$.
   - $\text{turnover}_0 = 0$, $\text{turnover}_t = \sum_{i=1}^K |w^{\text{held}}_{i,t} - w^{\text{held}}_{i,t-1}|$ for $t \ge 1$ (charges initial entry at $t=1$ and every rebalance change thereafter).
   - $\text{cost}_t = \text{turnover}_t \cdot (\text{sleeve\_rebalance\_cost\_bp} \times 10^{-4})$.
   - $\text{net\_ret}_t = \text{gross\_ret}_t - \text{cost}_t$, $E_t = \prod_{s=0}^t (1 + \text{net\_ret}_s)$.
   - Note: Sleeve-level rebalance cost captures linear portfolio reallocation friction (crossing spread + taker fees on underlying sleeve baskets); second-order intra-bar drift rebalancing ($O(r^2)$) is neglected at the sleeve-return abstraction layer and must be netted at the coin level (`apex/strategies/portfolio_blender.py`) prior to any live routing.
2. **Performance & Statistical Skepticism Metrics:**
   - **Sharpe:** $\frac{\bar{r}}{s_r} \sqrt{P_{\text{ann}}}$ (over invested return bars $t = 1 \dots T-1$).
   - **Sortino:** $\frac{\bar{r}}{\sqrt{\frac{1}{N} \sum \min(r_t, 0)^2}} \sqrt{P_{\text{ann}}}$ (`0.0` when downside deviation is zero for JSON-safety).
   - **Max Drawdown:** $\max_t (1 - E_t / \max_{s \le t} E_s) \in [0, 1]$.
   - **CAGR:** $E_{T-1}^{P_{\text{ann}} / \max(T-1, 1)} - 1$ (floored at `-1.0` if $E_{T-1} \le 0$).
   - **Calmar:** $\text{CAGR} / \text{MaxDD}$ (`0.0` when $\text{MaxDD} \le 10^{-12}$).
   - **Newey-West HAC t-stat** (Bartlett kernel, default 7 lags), **PSR**, and **DSR** (Bailey & López de Prado 2014, at firm `REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`).
3. **Causal Regime Attribution:**
   - Bar $t \ge 1$'s realized net return $\text{net\_ret}_t$ is attributed strictly to the **pre-bar active regime** $\hat{r}_{t-1}$ (decided before bar $t$ was observed), reporting bars, time share, mean bar return, compounded return, additive PnL contribution, conditional Sharpe, average gross, average turnover, and average sleeve weights per regime.
4. **Equal-Weight Benchmark Comparison:**
   - Naive Equal-Weight holds constant $w^{\text{eq}}_i = 1/K$ (lagged identically: enters at $t=1$ paying exact entry turnover cost `1.0 * cost_bp`, then holds constant $1/K$ across $t = 1 \dots T-1$). Reports side-by-side metrics and differences (`sharpe_diff`, `sortino_diff`, `calmar_diff`, `max_drawdown_reduction`, annualized Information Ratio).

---

## 8. Honest Failure Modes & Structural Risks

1. **Regime Transition Lag:** Strictly causal rolling windows (`realized_vol_window=24`, `trend_window=72`) and probability EMA smoothing inevitably lag sudden regime shifts by several bars; an overnight flash crash hits `w[t-1]` before `STRESS_LIQUIDATION` activates on bar `t`.
2. **Baseline Drift Under Multi-Month High-Vol Regimes:** If a high-volatility bear market persists longer than `0.5 * vol_baseline_window` (~12+ days on hourly defaults), the rolling median volatility baseline rises toward the crisis level, softening `vol_z`. Ex-ante volatility targeting (`target_ann_vol`) and the portfolio drawdown ladder remain active independent of `vol_z` as defense-in-depth.
3. **Sleeve-Level vs Coin-Level Execution Costs:** Reallocating between sleeves that share underlying coins (e.g., Carry and XS-ML both holding BTC/ETH) incurs lower real execution cost when netted at the coin book level, whereas unnetted sleeve-level cost accounting may overstate friction (conservative) or understate illiquid alt slippage during stress (requiring double-cost stress testing).
4. **Correlation Estimation Noise:** Rolling pairwise correlations over short windows ($W_{\text{corr}} = 48$) have sampling error $\approx (1 - \rho^2) / \sqrt{W_{\text{corr}}}$; setting `corr_threshold = 0.45` prevents false triggers from sampling noise on truly orthogonal sleeves ($\text{SE} \approx 0.14$).
5. **Defensive Floor Whipsaw vs Permanent De-Risking Trade-off:** A non-zero `dd_floor = 0.15` prevents permanent capital lock-out after drawdowns and enables organic recovery, but continues taking $15\%$ exposure if sleeves remain permanently broken (requiring external venue-level hard `HALT`/`FLATTEN` per `GROUND_TRUTH.md §4` for live deployment).

---

## 9. Pre-Registration Controls, Research Gates & Kill Criteria

Per `docs/GROUND_TRUTH.md` §5–§6, **before** any real historical evaluation or shadow deployment:

1. **Registration:** Merge this spec into `docs/HL_EDGE.md` and increment `apex/trials.py:REGISTRY_TRIALS` (currently `320`) by 1 cluster before touching archival sleeve return records.
2. **Holdout Discipline:** Seal the holdout period behind `apex.strategies.HoldoutGuard` (single-use write-before-read guard); never open holdout unless all development gates pass.
3. **Mandatory Controls:**
   - **Lookahead Shuffling Test (`GROUND_TRUTH.md §0.6 / §6.5`):** Scrambling all market and sleeve returns strictly after `t0` must leave `classify_market_regime_causal` and `compute_meta_weights` **bit-for-bit identical** for every bar $\le t_0$.
   - **Shuffled-Label Control:** Permuting sleeve returns across time (50+ deterministic seeds) must collapse excess net Sharpe vs Equal-Weight to $\le 0$.
   - **Cost & Delay Stress:** Must retain net Sharpe $> 0$ and beat Equal-Weight risk-adjusted drawdown under `2.0x` rebalance cost (`10+ bp`) and `1-bar` extra execution delay (`w.shift(2)`).
4. **Hard Kill Criteria:**

| Phase | Metric / Gate | Kill Threshold | Action |
|---|---|---|---|
| Unit / Property | Lookahead invariance | Any bit diff at $\le t_0$ | Hard fail; block merge |
| Offline Dev | Net Sharpe / DSR / PSR | Sharpe $< 0.75$ or DSR $< 0.90$ or PSR $< 0.95$ | Kill; do not open holdout |
| Offline Dev | Stress (2× cost / +1 bar lag) | Net Sharpe $\le 0.0$ | Kill |
| Offline Dev | Portfolio Max DD (`PORTFOLIO_GATES`) | Bootstrap 95th-pct Max DD $\ge 25\%$ | Kill |
| Offline Dev | Value-add vs Equal-Weight | Lower Calmar AND higher Max DD than Equal-Weight | Reject meta-allocator complexity |
| Sealed Holdout (1 open) | Net Sharpe / Max DD | Sharpe $< 0.50$ or Max DD $\ge 10\%$ (pilot cap) | Reject; no shadow promotion |
| Live / Shadow Boundary | Hard risk limits | Never overrides venue `HALT` / `FLATTEN` / `risk.json` | Reductions never blocked |
