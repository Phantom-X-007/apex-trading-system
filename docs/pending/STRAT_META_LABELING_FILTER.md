# Pre-Registration & Mathematical Specification: `meta_labeling_filter` — Institutional Meta-Labeling, Triple-Barrier Labeling & Purged Online Trade-Filter / Bet-Sizing Engine

**Status:** DRAFT pre-registration mathematical specification only (`docs/pending/STRAT_META_LABELING_FILTER.md`). **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged; zero execution on live or holdout market data; zero live order paths (`order_path = "paper"` / strictly offline research & filtering engine).

- **Implementation:** [`apex/strategies/meta_labeling_filter.py`](../../apex/strategies/meta_labeling_filter.py) (pure Python stdlib + `numpy`/`pandas` only; zero I/O, zero network, zero key/wallet/signing access, strictly JSON-safe outputs).
- **Verification Suite:** [`tests/test_meta_labeling_filter.py`](../../tests/test_meta_labeling_filter.py) (deterministic offline unit tests, exact PT/SL/TIME barrier & fee verification, strict barrier-resolution purging & embargo tests, mandatory `GROUND_TRUTH.md §0.6` bit-for-bit lookahead shuffling invariance test, informative-regime vs. random-noise shrinkage tests, shuffled-label null control, RFC-8259 JSON safety, and static AST zero-I/O/network/signing audit).
- **Methodological Foundation:** Marcos López de Prado, *Advances in Financial Machine Learning* (AFML), Ch. 3 (Labeling & Meta-Labeling), Ch. 7 (Purging & Embargoing), and Ch. 10 (Bet Sizing).
- **Constitutional Basis:** `docs/GROUND_TRUTH.md` §0 (Domain boundaries, Determinism, Causal invariants), §1.1 (Hyperliquid perpetual fee & slippage realism), §2 (Naive UTC closed-bar causality), §4 (Risk limits in force), §5 (Research discipline & gates), and §6 (Quant engineering mandates — math spec first, lookahead shuffling test, statistical skepticism, pure signal separation).

---

## 0. Purpose, Economic Separation & Causality Contract

In systematic trading, combining **side prediction** (long vs. short) and **bet sizing / trade selection** (whether and how aggressively to allocate capital given current market microstructure, volatility, crowding, and regime state) inside a single model forces one estimator to solve two structurally different statistical problems. Following AFML Ch. 3 & 10, `meta_labeling_filter` decouples them cleanly:

1. **Primary Model (exogenous input):** Supplies signed directional trade proposals $s_t \in \mathbb{R}$ (`+` = long, `-` = short, `0` = flat) with high recall (potentially noisy / regime-dependent false positives).
2. **Secondary Meta-Model (this engine):** Never overrides trade direction. Using strictly causal features $x_t \in \mathbb{R}^d$ (microstructure, realized volatility, funding crowding, cross-asset regime) and strictly **purged + embargoed** historical triple-barrier outcomes, it estimates the out-of-sample calibrated probability:
   $$\hat{p}_t = \hat{P}\!\big(\text{trade is profitable net of roundtrip costs} \mid x_t,\; \mathcal{F}^{\text{purged}}_t\big) \in (0, 1)$$
   and maps $\hat{p}_t$ smoothly to a sizing scalar $m(\hat{p}_t) \in [0, 1]$, emitting final sized signal:
   $$s^{\text{meta}}_t = s_t \cdot m(\hat{p}_t).$$

### Clock & Closed-Bar Contract (`GROUND_TRUTH.md` §2, §6.1)
- **Timestamps:** Monotonic increasing naive UTC bar index $t \in \{0, 1, \dots, T-1\}$. Each bar $t$ is labelled by its open time and becomes observable strictly at bar $t$'s close.
- **Decision & execution timing:** Primary signal $s_t$, features $x_t$, close price $P_t$, and volatility $\sigma_t$ are observed at bar $t$ close. An accepted trade opens at bar $t$'s close price $P_t$ and begins accruing mark-to-market returns on bar $t + 1$ (`close[t+1] / close[t] - 1`), paying roundtrip fees/slippage symmetrically (`0.5 * c` on entry activation at bar $t+1$ and `0.5 * c` on exit at `exit_idx`).
- **Determinism:** Pure functional transformations with zero stochasticity, zero disk/network I/O, and bit-for-bit reproducibility.

---

## 1. Triple-Barrier Labeling (`compute_triple_barrier_labels`)

Given strictly aligned close series $P_t > 0$, primary signals $s_t$, and strictly causal volatility series $\sigma_t > 0$, define parameters:
- Profit-take multiplier $\alpha_{\text{pt}} = \text{pt\_mult} \ge 0$ (default `2.0`; `0.0` disables the upper barrier),
- Stop-loss multiplier $\alpha_{\text{sl}} = \text{sl\_mult} \ge 0$ (default `1.5`; `0.0` disables the lower barrier),
- Vertical time-expiration horizon $H = \text{max\_hold\_bars} \ge 1$ (default `24`),
- Roundtrip execution cost $c = \text{roundtrip\_cost\_bp} / 10\,000$ (default `12.0 bp = 0.0012`).

### 1.1 Causal Default Volatility Estimator (`compute_causal_volatility`)
When `vol_series` is not explicitly supplied to `apply_causal_meta_filter`, per-bar volatility $\sigma_t$ is computed strictly causally from close log-returns $r_s = \ln(P_s / P_{s-1})$ ($s \ge 1$, non-positive/non-finite masked to `NaN`):
$$\sigma_t = \max\!\Big(\operatorname{sd}_{ddof=1}\!\big(r_{\max(1,\, t - W_v + 1) .. t}\big),\; \sigma_{\min}\Big),$$
defined once at least `vol_min_periods` finite returns exist in the trailing window $W_v = \text{vol\_window}$ (default `24`, `vol_min_periods = 8`, $\sigma_{\min} = 10^{-4}$). Because $\sigma_t$ depends solely on $P_{0..t}$, future mutations strictly after $t_0$ cannot perturb $\sigma_{0..t_0}$.

### 1.2 Dynamic Volatility-Scaled Barriers & First-Passage Resolution
For every bar $i \in \{0, \dots, T - 2\}$ with $|s_i| > \text{signal\_threshold}$, finite $P_i > 0$, and finite $\sigma_i > 0$:
- Direction $d_i = +1$ if $s_i > 0$ else $-1$.
- Effective volatility $\tilde{\sigma}_i = \max(\sigma_i, \sigma_{\text{floor}})$.
- Dynamic barriers on signed directional gross return:
  $$u_i = +\alpha_{\text{pt}} \tilde{\sigma}_i \quad (\text{if } \alpha_{\text{pt}} > 0), \qquad \ell_i = -\alpha_{\text{sl}} \tilde{\sigma}_i \quad (\text{if } \alpha_{\text{sl}} > 0).$$
- Scan forward sequentially over $k = i + 1, i + 2, \dots, \min(i + H, T - 1)$ (skipping non-finite/non-positive intermediate closes):
  $$r^{\text{gross}}_{i \to k} = d_i \cdot \left(\frac{P_k}{P_i} - 1\right).$$
  - **Profit-Take (`PT`):** If $\alpha_{\text{pt}} > 0$ and $r^{\text{gross}}_{i \to k} \ge u_i$, stop immediately at the first-passage bar:
    $$\text{exit\_idx} = k, \qquad \text{barrier\_hit} = \texttt{"PT"}, \qquad \text{truncated} = \texttt{False}.$$
  - **Stop-Loss (`SL`):** Else if $\alpha_{\text{sl}} > 0$ and $r^{\text{gross}}_{i \to k} \le \ell_i$, stop immediately at the first-passage bar:
    $$\text{exit\_idx} = k, \qquad \text{barrier\_hit} = \texttt{"SL"}, \qquad \text{truncated} = \texttt{False}.$$
  - **Vertical Expiration (`TIME`):** If neither horizontal barrier is touched across $(i, \min(i + H, T - 1)]$, exit at the final valid bar $k^*$ in that horizon:
    $$\text{exit\_idx} = k^*, \qquad \text{barrier\_hit} = \texttt{"TIME"}, \qquad \text{truncated} = \mathbb{I}(i + H > T - 1 \;\lor\; k^* < i + H).$$

Because $r^{\text{gross}}_{i \to k}$ is a single scalar close-to-close return at bar $k$ and $u_i > 0 > \ell_i$, `PT` and `SL` are mutually exclusive at every bar (zero tie-break ambiguity).

### 1.3 Net-of-Cost Realized Return & Binary Meta-Label
Every event records exact `entry_idx`, `exit_idx`, `entry_bar`, `exit_bar`, `barrier_hit`, `hold_bars = exit_idx - entry_idx`, `gross_return`, `cost = c`, `net_return`, and binary meta-label:
$$r^{\text{net}}_i = r^{\text{gross}}_{i \to \text{exit\_idx}} - c, \qquad y_i = \mathbb{I}\!\left(r^{\text{net}}_i > 0\right) \in \{0, 1\}.$$

**Economic exactness:** Even if price touches `+pt_mult * sigma_i` during an ultra-low-volatility regime where `pt_mult * sigma_i <= c`, the realized trade loses money after fees and is labelled $y_i = 0$. Conversely, a `TIME`-expired trade that finishes above $+c$ net of costs is labelled $y_i = 1$. Thus the meta-model directly estimates $P(\text{profitable\_net\_of\_fees} \mid x_t)$.

### 1.4 Execution Cost Grounding (`GROUND_TRUTH.md` §1.1)
- Hyperliquid perpetual base-tier taker fee: `4.5 bp` per side (`9.0 bp` roundtrip); top-10 liquid slippage `2.0 bp/side` (`4.0 bp` roundtrip) $\implies$ `13.0 bp` roundtrip (`12.0 bp` default corresponds to `4.5 bp` taker + `1.5 bp` slippage per side, or mixed taker/maker execution).
- Non-top-10 altcoin conservative taker roundtrip: `2 * (4.5 + 6.0) = 21.0 bp`; double-cost stress: `24.0–42.0 bp`.
- Note: Per `GROUND_TRUTH.md §1.1`, funding settlements, tick/lot precision rounding, `$10` minimum notional, and IOC rejections belong to venue-specific execution tests and must be added when evaluating on real exchange data.

---

## 2. Strict Barrier-Resolution Purging & Embargoing (Anti-Lookahead Law)

A classic ML lookahead bug in financial time series is training a bar-$t$ classifier on all historical signals whose **entry** occurred before $t$ (`entry_idx < t`). Because a triple-barrier trade opened at $i < t$ may remain unresolved until `exit_idx > t`, its label $y_i$ embeds future price realizations $(P_{t+1}, \dots, P_{\text{exit\_idx}})$ that are strictly unknowable at time $t$!

### 2.1 Exact Purging & Embargo Filtration (`select_purged_training_events`)
At prediction bar $t \in \{0, \dots, T-1\}$, given embargo buffer $e = \text{embargo\_bars} \ge 0$ (default `1`), the admissible training event set $\mathcal{E}^{\text{train}}_t$ is defined strictly by **barrier resolution**:
$$\mathcal{E}^{\text{train}}_t = \Big\{\, \text{ev} \in \mathcal{E} \;:\; \neg\,\text{ev.truncated} \;\land\; \text{ev.exit\_idx} + e \le t \,\Big\}.$$

When an optional rolling training window `train_window_events = M` is configured, $\mathcal{E}^{\text{train}}_t$ retains only the $M$ most recently resolved events ordered deterministically by `(exit_idx, entry_idx)`.

### 2.2 Formal Proof of Bit-for-Bit Causal Invariance (`GROUND_TRUTH.md` §0.6)
Fix any cutoff bar $t_0 \in \{0, \dots, T - 1\}$ and arbitrarily scramble or shock all prices $P_s$, signals $s_s$, and features $x_s$ for all $s > t_0$. Consider any prediction bar $t \le t_0$:
1. Every event with `entry_idx` $> t_0$ has `exit_idx` $> t_0 \ge t$, hence is excluded in both original and scrambled datasets.
2. Every event with `entry_idx` $= i \le t_0$ whose barrier resolves on $(i, t_0]$ (hitting `PT`, `SL`, or full horizon $i + H \le t_0$) depends exclusively on $(P_i, \dots, P_{\text{exit\_idx}}, \sigma_i, s_i)$ with indices $\le t_0$, so its `(exit_idx, net_return, label, truncated=False)` and training feature vector $x_i$ are **bit-for-bit identical**.
3. Every event with `entry_idx` $= i \le t_0$ that neither hits `PT`/`SL` on $(i, t_0]$ nor satisfies $i + H \le t_0$ either resolves strictly after $t_0$ (`exit_idx > t0 >= t`) or is right-censored (`truncated=True`). In BOTH cases it fails `not truncated and exit_idx + embargo_bars <= t` and is strictly excluded in both original, scrambled-future, and prefix-truncated `[:t0+1]` runs.

Therefore, the ordered training dataset $(X_{\text{train}, t}, y_{\text{train}, t})$, fitted parameters $(w_t, b_t)$, out-of-sample probability $\hat{p}_t$, bet size $m(\hat{p}_t)$, sized signal $s^{\text{meta}}_t$, and lagged MTM portfolio PnL at every bar $t \le t_0$ are **bit-for-bit invariant** to all data strictly after $t_0$.

---

## 3. Pure-NumPy Calibrated L2-Regularized Logistic Meta-Classifier

Functions: `fit_l2_logistic(X, y, l2_reg=1.0, max_iter=30)` and `predict_proba_l2_logistic(X, coef, intercept)`.

### 3.1 Strictly Training-Fold Standardization & Missing-Value Imputation
Given training matrix $X \in \mathbb{R}^{n \times d}$ (from $\mathcal{E}^{\text{train}}_t$ ONLY) and binary labels $y \in \{0, 1\}^n$:
1. For each feature column $j \in \{1, \dots, d\}$, compute training-fold mean $\mu_j$ over finite training entries (fallback `0.0` if all entries are non-finite) and impute non-finite entries with $\mu_j$:
   $$\bar{X}_{i,j} = \begin{cases} X_{i,j} & \text{if } X_{i,j} \text{ is finite}, \\ \mu_j & \text{otherwise.} \end{cases}$$
2. Compute training-fold population standard deviation $s_j = \sqrt{\frac{1}{n}\sum_{i=1}^n (\bar{X}_{i,j} - \mu_j)^2}$. Define active mask $A_j = \mathbb{I}(s_j > 10^{-12})$.
3. Standardize strictly inside the training fold:
   $$\tilde{X}_{i,j} = \begin{cases} (\bar{X}_{i,j} - \mu_j) / s_j & \text{if } A_j = 1, \\ 0.0 & \text{if } A_j = 0. \end{cases}$$

### 3.2 Penalized Convex Objective & IRLS / Newton-Raphson Solver
Let $Z = [\mathbf{1}, \tilde{X}] \in \mathbb{R}^{n \times (d+1)}$, parameter vector $\theta = (\tilde{b}, \tilde{w}^\top)^\top \in \mathbb{R}^{d+1}$, nonnegative sample weights $\omega_i$ (default $\omega_i = 1$), and diagonal penalty matrix $R = \operatorname{diag}(0, \lambda, \dots, \lambda)$ with $\lambda = \text{l2\_reg} \ge 0$. **Only the feature slopes $\tilde{w}$ are L2-penalized; the intercept $\tilde{b}$ is unpenalized** so the classifier stays calibrated to the empirical base rate.

Minimize the strictly convex penalized negative log-likelihood:
$$J(\theta) = \sum_{i=1}^n \omega_i \Big[\operatorname{softplus}(Z_i^\top \theta) - y_i (Z_i^\top \theta)\Big] + \frac{1}{2} \theta^\top R \theta,$$
where $\operatorname{softplus}(u) = \max(u, 0) + \ln(1 + e^{-|u|})$ avoids exponential overflow for all $u \in \mathbb{R}$.

- **Single-class degenerate guard:** If all training labels are identical ($\sum \omega_i y_i = 0$ or $\sum \omega_i y_i = \sum \omega_i$), exact MLE diverges to $\pm\infty$. Instead, set $\tilde{w} = \mathbf{0}$ identically and calibrate $\tilde{b}$ via the finite Jeffreys $\operatorname{Beta}(\tfrac{1}{2}, \tfrac{1}{2})$ posterior:
  $$\hat{p}_{\text{const}} = \frac{\sum_i \omega_i y_i + 0.5}{\sum_i \omega_i + 1.0} \in (0, 1), \qquad \tilde{b} = \ln\!\left(\frac{\hat{p}_{\text{const}}}{1 - \hat{p}_{\text{const}}}\right).$$
- **Two-class Newton-Raphson / IRLS:** Initialize $\tilde{w}^{(0)} = \mathbf{0}$, $\tilde{b}^{(0)} = \ln\frac{\bar{y}_{\text{clip}}}{1 - \bar{y}_{\text{clip}}}$ ($\bar{y}_{\text{clip}} = \operatorname{clip}(\bar{y}, 10^{-4}, 1 - 10^{-4})$). At iteration $k = 0, \dots, \text{max\_iter}-1$:
  $$p^{(k)} = \sigma\!\big(Z \theta^{(k)}\big), \qquad W^{(k)}_i = \omega_i \cdot \max\!\big(p^{(k)}_i (1 - p^{(k)}_i),\; 10^{-12}\big),$$
  $$g^{(k)} = Z^\top \!\big(\omega \odot (p^{(k)} - y)\big) + R \theta^{(k)}, \qquad H^{(k)} = Z^\top \operatorname{diag}(W^{(k)}) Z + R + 10^{-9} I_{d+1}.$$
  Solve $H^{(k)} \Delta^{(k)} = -g^{(k)}$ via `np.linalg.solve` (deterministic `lstsq` fallback if ill-conditioned), apply Armijo backtracking line search $\alpha \in \{1, 2^{-1}, \dots, 2^{-20}\}$ requiring $J(\theta^{(k)} + \alpha \Delta^{(k)}) \le J(\theta^{(k)}) + 10^{-4} \alpha (g^{(k)})^\top \Delta^{(k)}$, and update $\theta^{(k+1)} = \theta^{(k)} + \alpha \Delta^{(k)}$ until $\|\alpha \Delta^{(k)}\|_\infty < \text{tol}$ and $\|g^{(k)}\|_\infty < 10 \cdot \text{tol}$.

### 3.3 Exact Affine Back-Transformation to Raw Feature Space
Because standardization is affine, fold $(\mu, s)$ algebraically into raw coordinates `(coef, intercept)`:
$$w_j = \begin{cases} \tilde{w}_j / s_j & \text{if } A_j = 1, \\ 0.0 & \text{if } A_j = 0, \end{cases} \qquad b = \tilde{b} - \sum_{j=1}^d \mu_j w_j.$$
Then for any raw feature row $x \in \mathbb{R}^d$:
$$x^\top w + b = \sum_{j: A_j = 1} \frac{x_j - \mu_j}{s_j}\tilde{w}_j + \tilde{b} = \tilde{x}^\top \tilde{w} + \tilde{b}, \qquad \hat{p}(x) = \sigma(x^\top w + b).$$
Thus `fit_l2_logistic` applies scale-invariant L2 shrinkage strictly on training-fold standardized features while returning standard `(coef, intercept)` directly consumable by `predict_proba_l2_logistic(X, coef, intercept)`.

---

## 4. Smooth Bet-Sizing Function (`meta_probability_to_size`)

Given out-of-sample calibrated probability $\hat{p} \in [0, 1]$, threshold $p_{\min} = \text{min\_prob} \in [0, 1)$, saturation cap $p_{\max} = \text{max\_prob} \in (p_{\min}, 1]$, and curvature exponent $\gamma = \text{power} > 0$:

$$u(\hat{p}) = \operatorname{clip}\!\left(\frac{\hat{p} - p_{\min}}{p_{\max} - p_{\min}},\; 0.0,\; 1.0\right),$$

- **Default power / fractional-Kelly ramp (`method="power"`, default $\gamma = 1.0$, $p_{\min} = 0.52$, $p_{\max} = 0.80$):**
  $$m(\hat{p}) = \begin{cases}
  0.0 & \text{if } \hat{p} \le p_{\min} \text{ or } \hat{p} \text{ is non-finite}, \\
  u(\hat{p})^\gamma & \text{if } p_{\min} < \hat{p} < p_{\max}, \\
  1.0 & \text{if } \hat{p} \ge p_{\max}.
  \end{cases}$$
- **Optional $C^1$-smoothstep ramp (`method="smoothstep"`):** $m(\hat{p}) = \big(3 u(\hat{p})^2 - 2 u(\hat{p})^3\big)^\gamma \in [0, 1]$.

### Economic Interpretation (Fractional Kelly Equivalence)
For a binary trade payoff $+b$ on win and $-1$ on loss (where $b \approx \alpha_{\text{pt}} / \alpha_{\text{sl}}$ adjusted for costs), the unconstrained Kelly fraction is:
$$f^*(\hat{p}) = \frac{b \hat{p} - (1 - \hat{p})}{b} = \frac{b + 1}{b}\!\left(\hat{p} - p_{\text{be}}\right), \qquad p_{\text{be}} = \frac{1}{b + 1}.$$
Choosing $p_{\min} \ge p_{\text{be}}$ (e.g. `0.52` providing a strict positive-EV safety margin even for symmetric $b \approx 1$ setups) makes the default linear ramp ($\gamma = 1.0$) mathematically identical to **capped fractional Kelly sizing** in $[0, 1]$: zero allocation below breakeven confidence, smooth linear scaling with conviction above $p_{\min}$, and hard saturation at $1.0$ past $p_{\max}$.

---

## 5. Online Causal Evaluation & Head-to-Head Metrics (`apply_causal_meta_filter`)

### 5.1 Out-of-Sample Calibration & Classification Metrics
Evaluated strictly on resolved OOS primary-signal events ($\neg \text{ev.truncated}$ and $\hat{p}_{\text{ev.entry\_idx}}$ finite):
- **Brier Score:** $\text{BS} = \frac{1}{N} \sum_{i=1}^N (\hat{p}_i - y_i)^2 \in [0, 1]$ (lower is better).
- **Climatology Benchmark & Brier Skill Score:** $\text{BS}_{\text{clim}} = \bar{y}(1 - \bar{y})$, $\text{BSS} = 1 - \text{BS} / \text{BS}_{\text{clim}}$ (positive iff meta-model improves probability calibration over a constant base rate).
- **Precision, Recall, F1, Accuracy:** Evaluated at the trade-acceptance threshold $\hat{y}_i = \mathbb{I}(\hat{p}_i \ge p_{\min})$.

### 5.2 Bar-by-Bar Mark-to-Market Triple-Barrier Book Simulator
To produce an honest, apples-to-apples comparison between **Primary Unfiltered** and **Meta-Filtered** over the exact same out-of-sample active window `[first_oos_idx .. T-1]` (plus full-sample transparency):
- Both books execute sequentially under identical `(pt_mult, sl_mult, max_hold_bars, roundtrip_cost_bp)` rules with no overlapping position stacking: while flat, a non-zero signal at bar $t$ close opens a position of signed notional `sign(sig_t) * size_t` (`size_t = abs(primary_signals[t])` for Primary; `size_t = abs(sized_signals[t])` for Meta-Filtered) at $P_t$, holding until `PT`, `SL`, or `TIME` resolves.
- On each held bar $k \in [t_{\text{entry}} + 1, t_{\text{exit}}]$, mark-to-market return is $\Delta r_k = \text{pos} \cdot \frac{P_k - P_{k-1}}{P_{\text{entry}}}$, minus $0.5 c \cdot \text{size}$ on the first held bar $t_{\text{entry}} + 1$ and $0.5 c \cdot \text{size}$ on exit bar $t_{\text{exit}}$, so $\sum_{k=t_{\text{entry}}+1}^{t_{\text{exit}}} \Delta r_k = \text{size} \cdot r^{\text{net}}$ identically while preserving true intra-trade MTM drawdowns.
- Reported metrics (strictly finite and RFC-8259 JSON-safe):
  - **Annualized Sharpe:** $\frac{\bar{r}}{\operatorname{sd}_{ddof=1}(r)} \sqrt{\text{bars\_per\_year}}$ (`0.0` if zero variance).
  - **Profit Factor:** $\frac{\sum \max(\text{pnl}_m, 0)}{\sum \max(-\text{pnl}_m, 0)}$, capped cleanly at `PROFIT_FACTOR_CAP = 999.0` when winning trades exist with zero losses (`0.0` if zero trades) to guarantee strict JSON finiteness (`allow_nan=False`).
  - **Max Drawdown:** $\max_t (1 - E_t / \max_{s \le t} E_s)$ on compounded bar-by-bar MTM equity $E_t = \max(10^{-12}, E_{t-1}(1 + r_t))$.
  - **Trade Count, Win Rate, Total Return, Average Net Trade Return, Average Exposure.**

---

## 6. Honest Failure Modes & Research Limitations

1. **Non-Stationary Regime Drift (Concept Drift):** An expanding training window (`train_window_events=None`) weights ancient market regimes equally with recent regimes. If the relationship between microstructure features and primary-signal profitability inverts across macro cycles, an expanding window adapts slowly; use `train_window_events` only after pre-registering it on development data.
2. **Label-Resolution Delay (Purging Lag):** Because trades cannot enter the training set until `exit_idx + embargo_bars <= t`, long `max_hold_bars` horizons delay meta-model learning during fast regime transitions. Tightening `max_hold_bars` speeds adaptation at the cost of noisier short-horizon labels.
3. **Close-to-Close Barrier Approximation:** Scanning barriers on bar closes ignores intra-bar high/low wick excursions (which could trigger exchange stop-losses before bar close in live execution). Live deployment requires OHLC/tick-level barrier verification and realistic slippage on stop orders.
4. **Linear Decision Boundary:** L2-regularized logistic regression captures monotone log-odds relationships cleanly with minimal overfitting risk, but cannot capture pure XOR / non-monotonic feature interactions unless nonlinear causal features (e.g. volatility z-score squared, regime indicators) are engineered explicitly in `features_df`.
5. **Over-Filtering / Under-Trading Risk:** Setting `min_prob` too high relative to the primary strategy's true base rate can drive trade count toward zero, starving statistical power (`< 100` trades fails `PORTFOLIO_GATES`).
6. **Unpriced Venue Tail Risks (`GROUND_TRUTH.md` §1.1):** Funding payments during multi-bar holds, variable book depth, partial/rejected IOC orders, exchange ADL, and delistings are not included in the fixed `roundtrip_cost_bp` abstraction and must be priced in venue-specific backtests before any paper promotion.

---

## 7. Pre-Registration Controls, Pass Bar & Kill Criteria (`GROUND_TRUTH.md` §5)

### 7.1 Mandatory Controls (Before Any Real-Data Claim)
1. **Bit-for-Bit Lookahead Shuffling Invariance (`GROUND_TRUTH.md` §0.6):** Scrambling all prices, primary signals, and features strictly after any cutoff $t_0$ must leave `p_hat`, `meta_size`, `sized_signals`, and `timeseries` at $\le t_0$ bit-for-bit identical (`check_exact=True`).
2. **Strict Purging Audit:** Zero training event at any bar $t$ may have `ev.truncated == True` or `ev.exit_idx + embargo_bars > t`.
3. **Random-Noise & Shuffled-Label Null Controls:** Feeding pure random features independent of outcomes — or randomly permuting historical labels — must keep L2-regularized standardized weights shrunk toward zero, OOS Brier skill score $\le 0$, and fail to manufacture spurious positive Sharpe improvement over the unfiltered primary baseline.

### 7.2 Real-Data Validation Protocol & Kill Criteria
- **Splits:** Follow `GROUND_TRUTH.md §5` single-use holdout discipline (e.g., Binance perp development through `2024-12-31`, locked single-use holdout `2025-01-01` to `2026-09-30`, opened at most once via `apex.validation.holdout.open_once`).
- **Pass Bar (`PORTFOLIO_GATES` + Meta-Filter Uplift):**
  - Meta-Filtered portfolio passes `PORTFOLIO_GATES`: Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ at live `REGISTRY_TRIALS` (`FIRM_SR_SD = 0.91`), bootstrap 95th-percentile max drawdown $< 25\%$, $\ge 100$ executed OOS trades.
  - Strictly improves OOS net Sharpe, Profit Factor, and Max Drawdown over Primary Unfiltered at both `1x` and `2x` roundtrip cost stress (`24 bp`+) and `1-bar-late` execution, with positive OOS Brier Skill Score ($\text{BSS} > 0$).
  - Holdout survival: Net Sharpe $> 0.50$, positive uplift over unfiltered primary, max drawdown $< 25\%$.
- **Immediate Kill Criteria:**
  1. Any violation of bit-for-bit lookahead invariance or purging law.
  2. OOS Brier Skill Score $\le 0$ on development (meta-model adds variance without probability skill).
  3. Failure to beat unfiltered primary net Sharpe or Max DD at `2x` roundtrip costs.
  4. Holdout failure (logged transparently as `FAILS HOLDOUT`; zero post-hoc threshold or `l2_reg` retuning).
- **Registration & Authorization Boundary:** Counts as **one trial cluster** (`meta_labeling_filter`) upon main-agent merge into `docs/HL_EDGE.md`. Passing offline tests, development, and holdout authorizes **only** a forward paper shadow run — never funded live execution without explicit owner authorization (`AGENTS.md`).
