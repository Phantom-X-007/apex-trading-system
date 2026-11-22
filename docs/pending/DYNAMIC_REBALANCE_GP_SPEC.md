# APEX Creative Idea #11 — Multi-Horizon Garleanu-Pedersen Dynamic Optimal Rebalancing & Aim-Portfolio Control Engine

**Status:** DRAFT mathematical specification only (`docs/pending/`). **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS`) is unchanged; zero live order paths, zero network calls, zero secrets, and zero disk writes.

- **Implementation:** [`apex/fund/dynamic_rebalance_qp.py`](../../apex/fund/dynamic_rebalance_qp.py) (strictly offline, deterministic, pure Python stdlib + `numpy`/`scipy.linalg` only; zero network, signing, or file I/O; strict `allow_nan=False` JSON-safe telemetry).
- **Verification suite:** [`tests/test_dynamic_rebalance_qp.py`](../../tests/test_dynamic_rebalance_qp.py) (offline deterministic unit, Riccati DARE residual, persistence-weighting, hard-constraint, causal backtest, bit-for-bit lookahead shuffling, JSON-safety, and AST purity tests).
- **Ground-truth references:** [`docs/GROUND_TRUTH.md`](../GROUND_TRUTH.md) (§0, §1.1, §2, §4, §5, §6), [`apex/strategies/l1_qp_optimizer.py`](../../apex/strategies/l1_qp_optimizer.py).
- **Academic foundation:** Gârleanu, N. & Pedersen, L. H. (2013), *"Dynamic Trading with Predictable Returns and Transaction Costs"*, *Journal of Finance*, 68(6), 2309–2340.

---

## 0. Motivation & System Constitution Alignment

Single-period mean-variance ("myopic Markowitz") rebalancing suffers from three compounding structural flaws on perpetual-futures portfolios such as Hyperliquid:

1. **Alpha-horizon blindness:** A 1-hour microstructure imbalance signal with high turnover and a 30-day macro/structural signal with identical point-in-time expected return receive identical single-period Markowitz weights, even though the fast signal decays before execution costs can be amortized.
2. **Quadratic book-impact destruction:** Jumping 100% of the way to the myopic Markowitz optimum on every rebalance sweeps deep into the L2 order book, incurring quadratic temporary impact $\frac{1}{2} \Delta w_t^\top \Lambda \Delta w_t$.
3. **Proportional fee churn:** Hyperliquid perpetual taker fees (`4.5 bp` base tier, `GROUND_TRUTH.md §1.1`) plus spread (`2.0 bp` top-10 liquid, `6.0 bp` smaller coins) penalize every tiny weight adjustment linearly via $\sum_i c_i |\Delta w_{t,i}|$, creating a sharp non-differentiable no-trade band around existing holdings.

The **Multi-Horizon Garleanu-Pedersen Dynamic Optimal Rebalancing & Aim-Portfolio Control Engine** solves all three rigorously while strictly honoring `docs/GROUND_TRUTH.md` §0 and §6:
- **Pure target-control math:** Pure deterministic functions of causal inputs; zero network I/O, zero disk writes, zero order signing or submission.
- **Pilot risk invariants enforced on every bar:** Hard mainnet pilot caps (`max_coin = 0.05`, `max_gross = 2.0`, optional dollar neutrality $|\mathbf{1}^\top w_t| \le 10^{-10}$) are enforced after every step; risk reductions are never blocked by the L1 no-trade band.
- **Strict causal integrity:** Every decision at bar $t$ uses exclusively information realized at or before close of bar $t$, verified by a bit-for-bit future-corruption invariance test and a shuffled-label null control.

---

## 1. Multi-Horizon Decaying Alpha Predictors

### 1.1 Units, Sign Conventions, and Causal Time Labels

- **Time grid:** Discrete uniform periods $t = 0, 1, \dots, T-1$ with `periods_per_year` $= P_Y$ ($365.0$ for 24/7 crypto daily UTC bars, $8760.0$ for 1-hour bars; `GROUND_TRUTH.md §1.2, §2`).
- **Weights:** Dimensionless signed fractions of portfolio equity $w_t \in \mathbb{R}^N$ ($w_{t,i} > 0$ long, $w_{t,i} < 0$ short).
- **Bar timing (`GROUND_TRUTH.md §2`):**
  - `asset_returns[t]` is the realized return vector $r_t \in \mathbb{R}^N$ over bar $t$ (from close $t-1$ to close $t$).
  - `factor_alphas_panel[t]` contains the $K$ alpha predictors observed at close of bar $t$ (strictly causal: uses only data $\le t$).
  - `funding_rates[t]` (optional) is the per-bar funding rate settled over bar $t$; per `GROUND_TRUTH.md §1.1`, longs pay positive funding and shorts receive it ($\text{funding\_pnl}_t = -w_{t-1}^\top \text{funding\_rates}_t$).
  - Target weights $w_t$ decided at close of bar $t$ incur execution costs at close of bar $t$ and earn bar $t+1$'s price return and funding.

### 1.2 Factor Mean-Reversion Dynamics

The portfolio tracks $N$ assets driven by $K$ alpha predictors with distinct exponential mean-reversion speeds $\Phi = \mathrm{diag}(\phi_1, \dots, \phi_K)$, where $\phi_k \in (0, 1]$:

$$f_{t+1} = (I_K - \Phi) f_t + \varepsilon_{t+1}, \qquad \mathbb{E}_t[\varepsilon_{t+1}] = 0.$$

Per-period expected returns conditional on information at close $t$ are additive across horizons:

$$r_{t+1} = \mu_t + u_{t+1}, \qquad \mu_t = \sum_{k=1}^{K} \mu_{t,k}, \qquad \mathrm{Cov}_t(u_{t+1}) = \Sigma \in \mathbb{S}_{++}^{N}.$$

Two equivalent factor input representations are supported:
1. **Per-asset factor alpha matrix:** $F_t \in \mathbb{R}^{N \times K}$, where $\mu_{t,k} = \omega_k F_{t,:,k}$ (with non-negative predictor weight $\omega_k \ge 0$).
2. **Common factor vector with loading matrix:** $f_t \in \mathbb{R}^K$ and $B \in \mathbb{R}^{N \times K}$, where $\mu_{t,k} = \omega_k B_{:,k} f_{t,k}$.

Each horizon's decay speed $\phi_k \in (0, 1]$ maps bijectively to its half-life $h_k > 0$ (in model periods) and autoregressive persistence $\psi_k = 1 - \phi_k \in [0, 1)$:

$$\psi_k = 1 - \phi_k = 2^{-1 / h_k} \iff \phi_k = 1 - 2^{-1 / h_k}, \qquad h_k = -\frac{\ln 2}{\ln(1 - \phi_k)} \quad (\phi_k < 1).$$

### 1.3 Canonical APEX Four-Horizon Taxonomy

| Horizon $k$ | Name | Physical Half-Life | Daily Clock ($P_Y=365$) $h_k$ | Daily $\phi_k$ | Hourly Clock ($P_Y=8760$) $h_k$ | Hourly $\phi_k$ |
|---:|---|---|---:|---:|---:|---:|
| 1 | `microstructure_1h` | 1 hour | $1/24 \approx 0.0417$ | $\approx 1.0000$ | $1.0$ | $0.5000$ |
| 2 | `carry_24h` | 24 hours | $1.0$ | $0.5000$ | $24.0$ | $0.0285$ |
| 3 | `unlock_momentum_7d` | 7 days | $7.0$ | $0.0943$ | $168.0$ | $0.00412$ |
| 4 | `macro_30d` | 30 days | $30.0$ | $0.0228$ | $720.0$ | $0.000962$ |

---

## 2. Exact Discrete-Time Algebraic Riccati Equation (DARE)

### 2.1 Infinite-Horizon Dynamic Control Objective

Given symmetric positive-definite (SPD) return covariance $\Sigma \in \mathbb{S}_{++}^N$, SPD quadratic temporary market-impact matrix $\Lambda \in \mathbb{S}_{++}^N$, risk aversion $\gamma > 0$, and per-period discount factor $\rho \in (0, 1)$ (default `0.999`), the quadratic dynamic trading problem is:

$$J(w_{t-1}, f_t) = \max_{\{w_s\}_{s \ge t}} \mathbb{E}_t \left[ \sum_{s=t}^{\infty} \rho^{s-t} \left( w_s^\top \mu_s - \frac{\gamma}{2} w_s^\top \Sigma w_s - \frac{1}{2} \Delta w_s^\top \Lambda \Delta w_s \right) \right], \qquad \Delta w_s = w_s - w_{s-1}.$$

The Bellman equation is:

$$J(w_{t-1}, f_t) = \max_{w_t \in \mathbb{R}^N} \left\{ w_t^\top \mu_t - \frac{\gamma}{2} w_t^\top \Sigma w_t - \frac{1}{2}(w_t - w_{t-1})^\top \Lambda (w_t - w_{t-1}) + \rho \, \mathbb{E}_t\left[ J(w_t, f_{t+1}) \right] \right\}.$$

With the exact linear-quadratic value ansatz:

$$J(w_{t-1}, f_t) = -\frac{1}{2} w_{t-1}^\top A_{ww} w_{t-1} + w_{t-1}^\top A_{wf} f_t + \frac{1}{2} f_t^\top A_{ff} f_t + c_0, \qquad A_{ww} \in \mathbb{S}_{++}^N,$$

the first-order condition with respect to $w_t$ is:

$$(\Lambda + a) w_t^* = \Lambda w_{t-1} + G f_t,$$

where:

$$a \equiv \gamma \Sigma + \rho A_{ww} \in \mathbb{S}_{++}^N, \qquad G \equiv B + \rho A_{wf}(I_K - \Phi).$$

### 2.2 Exact Riccati Equation, Value Curvature, and Optimal Trade Rate

Substituting $w_t^*$ into the quadratic part of the Bellman equation yields the value-function curvature matrix:

$$A_{ww} = \Lambda - \Lambda (\Lambda + a)^{-1} \Lambda = \Lambda (\Lambda + a)^{-1} a = a (\Lambda + a)^{-1} \Lambda = (\Lambda^{-1} + a^{-1})^{-1} \in \mathbb{S}_{++}^N.$$

Substituting $A_{ww}$ back into $a = \gamma \Sigma + \rho A_{ww}$ yields the exact **Discrete-Time Algebraic Riccati Equation (DARE)** for $a$:

$$a = \gamma \Sigma + \rho \, \Lambda (\Lambda + a)^{-1} a = \gamma \Sigma + \rho a - \rho a (\Lambda + a)^{-1} a.$$

**Exact SciPy DARE Correspondence:**
The standard discrete-time algebraic Riccati equation solved by `scipy.linalg.solve_discrete_are(A, B, Q, R)` is:

$$A^\top X A - X - A^\top X B (R + B^\top X B)^{-1} B^\top X A + Q = 0.$$

Setting $A = \sqrt{\rho} I_N$, $B = I_N$, $Q = \gamma \Sigma$, and $R = \Lambda$ reduces this identically to:

$$\rho X - X - \rho X (\Lambda + X)^{-1} X + \gamma \Sigma = 0 \iff X = \gamma \Sigma + \rho X - \rho X (\Lambda + X)^{-1} X,$$

so $a = X$ is the unique stabilizing SPD solution! Furthermore, the fixed-point map $T(X) = \gamma \Sigma + \rho \Lambda (\Lambda + X)^{-1} X$ is monotone and a strict contraction on $\mathbb{S}_{++}^N$ in Thompson's part metric, providing an exact deterministic fallback/polisher if ever needed.

The **optimal trade-rate matrix** $R$ and **optimal partial-rebalancing law** follow immediately from the FOC:

$$R = (\Lambda + a)^{-1} a, \qquad I_N - R = (\Lambda + a)^{-1} \Lambda,$$
$$\Delta w_t^{\text{GP}} = R \left( w_t^{\text{aim}} - w_{t-1} \right), \qquad w_t^{\text{GP}} = (I_N - R) w_{t-1} + R w_t^{\text{aim}}.$$

### 2.3 Structural Guarantees & Strict Monotonicity in Impact $\Lambda$

1. **SPD & Stability:** Since $\gamma \Sigma \succ 0$ and $\Lambda \succ 0$, both $a \succ \gamma \Sigma \succ 0$ and $A_{ww} = (\Lambda^{-1} + a^{-1})^{-1} \succ 0$.
2. **Eigenvalue Bounds on $R$:** $R = (\Lambda + a)^{-1} a$ is similar to the symmetric matrix $a^{1/2}(\Lambda + a)^{-1} a^{1/2} = (I_N + a^{-1/2} \Lambda a^{-1/2})^{-1}$, so all eigenvalues of $R$ are strictly real and lie in $(0, 1)$.
3. **Strict Decrease of $R$ as $\Lambda$ Increases:** Under any impact scaling $\Lambda(\kappa) = \kappa \Lambda_0$ ($\kappa > 0$), congruent diagonalization by $\Lambda_0^{-1/2}$ decomposes the DARE into $N$ decoupled scalar equations with normalized risk eigenvalues $d_i > 0$. Writing $r_i = x_i / (\kappa + x_i) \in (0, 1)$, the scalar Riccati relation $x_i = d_i + \rho \kappa r_i$ implies:
   $$\frac{\kappa}{d_i} = \frac{1 - r_i}{r_i \left(1 - \rho + \rho r_i\right)}.$$
   The right-hand side is strictly decreasing in $r_i \in (0, 1)$ (numerator strictly decreases, denominator strictly increases). Hence every eigenvalue $r_i(\kappa)$ of $R(\kappa \Lambda_0)$ — and therefore $\frac{1}{N} \mathrm{tr}(R)$ — is **strictly decreasing** in $\kappa$.
4. **Residual Certification:** Every solve verifies $\|a - (\gamma \Sigma + \rho a - \rho a R)\|_F < 10^{-10}$ (target tolerance $10^{-11}$).

---

## 3. Multi-Horizon Aim Portfolio

### 3.1 Exact Closed-Form Solution

Collecting the cross-term $w_{t-1}^\top (\cdot) f_t$ in the Bellman value recursion yields $A_{wf} = \Lambda (\Lambda + a)^{-1} G$, which gives the matrix equation for $G$:

$$G - \rho \Lambda (\Lambda + a)^{-1} G (I_K - \Phi) = B.$$

Defining the Aim Portfolio $w_t^{\text{aim}} \equiv a^{-1} G f_t$ so that $(\Lambda + a) w_t^* = \Lambda w_{t-1} + a w_t^{\text{aim}}$, for diagonal $\Phi = \mathrm{diag}(\phi_1, \dots, \phi_K)$ each horizon $k$ solves:

$$\left[ a + \big(1 - \rho (1 - \phi_k)\big) \Lambda \right] (\Lambda + a)^{-1} a \, w_{t,k}^{\text{aim}} = \mu_{t,k}.$$

Using the identity $(a + \Lambda)(\Lambda + a)^{-1} a = a$ and the Riccati identity $a - \rho A_{ww} = \gamma \Sigma$, the left-hand matrix simplifies **identically** to:

$$\gamma \Sigma + \rho \phi_k A_{ww}.$$

Hence the **exact closed-form multi-horizon Aim Portfolio** is:

$$w_t^{\text{aim}} = \sum_{k=1}^{K} w_{t,k}^{\text{aim}}, \qquad w_{t,k}^{\text{aim}} = \left( \gamma \Sigma + \rho \phi_k A_{ww} \right)^{-1} \mu_{t,k}.$$

### 3.2 Exact Forward-Looking Markowitz Equivalence (GP 2013 Theorem 2)

Because $a^{-1} A_{ww} = (\Lambda + a)^{-1} \Lambda = I_N - R$ and $a^{-1} = \left[ I_N - \rho (I_N - R) \right] (\gamma \Sigma)^{-1}$:

$$\left(\gamma \Sigma + \rho \phi_k A_{ww}\right)^{-1} = \left[ I_N - \rho (1 - \phi_k) (I_N - R) \right]^{-1} \left[ I_N - \rho (I_N - R) \right] (\gamma \Sigma)^{-1},$$

which expands into the exact exponentially weighted average of expected future Markowitz portfolios:

$$w_t^{\text{aim}} = \sum_{\tau=0}^{\infty} W_\tau \, \mathbb{E}_t\left[ w_{t+\tau}^{\text{Markowitz}} \right], \qquad W_\tau = \rho^\tau (I_N - R)^\tau \left[ I_N - \rho (I_N - R) \right], \qquad \sum_{\tau=0}^{\infty} W_\tau = I_N.$$

### 3.3 Persistence Monotonicity (Slow Alpha Dominates Fast Alpha)

For any two horizons with $0 < \phi_{\text{slow}} < \phi_{\text{fast}} \le 1$, since $\rho > 0$ and $A_{ww} \succ 0$:

$$0 \prec \gamma \Sigma \prec \gamma \Sigma + \rho \phi_{\text{slow}} A_{ww} \prec \gamma \Sigma + \rho \phi_{\text{fast}} A_{ww}.$$

By Löwner-order reversal of matrix inversion on $\mathbb{S}_{++}^N$:

$$(\gamma \Sigma)^{-1} \succ (\gamma \Sigma + \rho \phi_{\text{slow}} A_{ww})^{-1} \succ (\gamma \Sigma + \rho \phi_{\text{fast}} A_{ww})^{-1} \succ 0.$$

Therefore, for **any** nonzero alpha forecast vector $\mu \in \mathbb{R}^N \setminus \{0\}$ of identical strength across the two horizons:

$$\mu^\top w_{\text{Markowitz}} > \mu^\top w_{\text{slow}}^{\text{aim}} > \mu^\top w_{\text{fast}}^{\text{aim}} > 0.$$

Slow-decaying alphas (e.g., 7-day unlock/momentum and 30-day macro) receive strictly higher Aim-Portfolio allocation than equally strong fast-decaying alphas (e.g., 1-hour microstructure) because slow alpha persists long enough to justify paying trading costs.

---

## 4. Exact L1 Fee No-Trade Band & Hard Pilot Risk-Cap Projection

### 4.1 Hyperliquid Linear Fee Model (`GROUND_TRUTH.md §1.1`)

For each asset $i$, the one-way proportional transaction cost in dimensionless return units is:

$$c_i = \Big( (1 - \alpha_{\text{maker}}) \cdot f_{\text{taker}} + \alpha_{\text{maker}} \cdot f_{\text{maker}} + s_{\text{half}, i} \Big) \times 10^{-4},$$

with conservative Hyperliquid defaults:
- $f_{\text{taker}} = 4.5\text{ bp}$, $f_{\text{maker}} = 1.5\text{ bp}$, $\alpha_{\text{maker}} = 0.0$ (conservative 100% taker),
- $s_{\text{half}} = 2.0\text{ bp}$ (liquid perp slippage; custom per-asset `linear_cost_vec` supports `6.5 bp` top-10 / `10.5 bp` non-top-10 tiers matching `apex/strategies/l1_qp_optimizer.py`).

### 4.2 Constrained One-Step L1-Penalized GP Optimization

Combining the exact GP quadratic Bellman continuation with the proportional L1 fee penalty $\lambda_{L1} c_i |\Delta w_i|$ and optional minimum-trade deadband $\delta_{\min} = \text{min\_trade\_bp} \times 10^{-4}$ yields the strictly convex single-step problem:

$$\min_{w \in \mathcal{F}} \; \frac{1}{2} \left( w - w_t^{\text{GP}} \right)^\top H \left( w - w_t^{\text{GP}} \right) + \sum_{i=1}^{N} \tilde{c}_i \left| w_i - w_{t-1, i} \right|,$$

where $H = \Lambda + a \in \mathbb{S}_{++}^N$, $w_t^{\text{GP}} = w_{t-1} + R (w_t^{\text{aim}} - w_{t-1})$, and the effective L1 threshold is:

$$\tilde{c}_i = \max\left( \lambda_{L1} c_i, \; H_{ii} \, \delta_{\min} \right).$$

**Exact KKT Zero-Trade Certificate:**
If $w_{t-1} \in \mathcal{F}$ and every coordinate satisfies:

$$\left| \left[ a (w_t^{\text{aim}} - w_{t-1}) \right]_i \right| \le \tilde{c}_i \qquad \forall i \in \{1, \dots, N\},$$

then $w_t^* = w_{t-1}$ is the **exact global optimum** with zero trade ($\Delta w_t = \mathbf{0}$) and zero transaction cost.

### 4.3 Hard Mainnet Pilot Feasible Set & Exact Closed-Form Projection

Per `docs/GROUND_TRUTH.md §4` (`mainnet.py:112-114`), the hard pilot feasible polytope is:

$$\mathcal{F} = \left\{ w \in \mathbb{R}^N : |w_i| \le w_{\max}\; (0.05), \quad \|w\|_1 \le G_{\max}\; (2.0), \quad (\mathbf{1}^\top w = 0 \text{ if dollar\_neutral}) \right\}.$$

The exact Euclidean projection $\Pi_{\mathcal{F}}(x) = \arg\min_{w \in \mathcal{F}} \frac{1}{2} \|w - x\|_2^2$ is solved to machine precision (`< 1e-13`) via exact KKT decomposition:

1. **Non-neutral (`dollar_neutral = False`):** Clip $y = \mathrm{clip}(x, -w_{\max}, w_{\max})$. If $\|y\|_1 \le G_{\max}$, return $y$; otherwise bisect the unique $\nu > 0$ solving $\sum_i \min(w_{\max}, \max(|x_i| - \nu, 0)) = G_{\max}$ and restore signs.
2. **Dollar-neutral (`dollar_neutral = True`, $N \ge 2$):**
   - **Phase 1 ($\nu = 0$):** Bisect the unique $\mu_0 \in \mathbb{R}$ solving $\sum_i \mathrm{clip}(x_i - \mu_0, -w_{\max}, w_{\max}) = 0$. Let $w^{(0)} = \mathrm{clip}(x - \mu_0, -w_{\max}, w_{\max})$. If $\|w^{(0)}\|_1 \le G_{\max}$, return $w^{(0)}$ (exact KKT optimum).
   - **Phase 2 ($\nu > 0$, active gross cap):** Parameterize $u_+ = \mu + \nu$ and $u_- = \mu - \nu$. Because $\frac{1}{2}\|w^{(0)}\|_1 > \frac{1}{2} G_{\max}$, the long and short sums decouple into two independent strictly monotone 1D equations:
     $$\sum_{i=1}^N \min\big(w_{\max}, \max(x_i - u_+, 0)\big) = \frac{G_{\max}}{2}, \qquad \sum_{i=1}^N \min\big(w_{\max}, \max(u_- - x_i, 0)\big) = \frac{G_{\max}}{2},$$
     with $u_+ > \mu_0 > u_-$ guaranteed, ensuring non-overlapping long/short legs and exact satisfaction of $|w_i| \le w_{\max}$, $\|w\|_1 = G_{\max}$, and $|\mathbf{1}^\top w| \le 10^{-13} \ll 10^{-10}$.

### 4.4 Deterministic Consensus ADMM Solver

When the zero-trade certificate does not trigger (or $w_{t-1} \notin \mathcal{F}$ after return drift), the strictly convex L1-GP problem is solved deterministically by 2-block Consensus ADMM with optimal penalty $\sigma = \sqrt{\lambda_{\min}(H)\lambda_{\max}(H)}$ and a single pre-factored SPD Cholesky of $(H + 2\sigma I_N)$:

1. $w^{m+1} = (H + 2\sigma I_N)^{-1} \left( H w_t^{\text{GP}} + \sigma(z_1^m - u_1^m + z_2^m - u_2^m) \right)$
2. $z_1^{m+1} = \Pi_{\mathcal{F}}(w^{m+1} + u_1^m)$
3. $z_2^{m+1} = w_{t-1} + S_{\tilde{c}/\sigma}(w^{m+1} + u_2^m - w_{t-1})$
4. $u_1^{m+1} = u_1^m + w^{m+1} - z_1^{m+1}, \quad u_2^{m+1} = u_2^m + w^{m+1} - z_2^{m+1}$.

Returning $z_1$ guarantees hard feasibility in $\mathcal{F}$ on **every single bar**, including immediate trimming if prior-bar return drift pushed any asset above `max_coin` or `max_gross`.

---

## 5. Head-to-Head Strictly Causal Backtest Protocol

`simulate_gp_vs_naive_causal(...)` evaluates two strategies over identical asset returns, multi-horizon causal alpha panels, and identical execution friction:

1. **Naive Full-Rebalance Markowitz:** At close of bar $t$, forms $w_t^{\text{Markowitz}} = (\gamma \Sigma_t)^{-1} \mu_t$ and rebalances fully to $w_t^{\text{naive}} = \Pi_{\mathcal{F}}(w_t^{\text{Markowitz}})$.
2. **Garleanu-Pedersen Dynamic Aim Control:** At close of bar $t$, executes `step_dynamic_rebalance(...)` from drifted prior holdings $w_{t-1}^{\text{drift}}$ toward $w_t^{\text{aim}}$ at Riccati rate $R_t$, with L1 fee no-trade band and hard projection $\Pi_{\mathcal{F}}$.

**Strict Per-Bar Causal Order ($t = 0, \dots, T-1$):**
1. **Realize PnL & Drift:** Held weights from bar $t-1$ earn `asset_returns[t]` (and `-funding_rates[t]` if provided); weights drift causally via $w_{t-1}^{\text{drift}} = w_{t-1} \odot (1 + r_t) / \max(0.5, 1 + w_{t-1}^\top r_t)$.
2. **Causal Covariance:** Either fixed a priori SPD `cov_matrix`, or rolling causal analytical Ledoit-Wolf shrinkage over `asset_returns[max(0, t - cov_window + 1) : t + 1]` (never reading index $> t$).
3. **Rebalance & Friction:** Compute target $w_t$, trade $\Delta w_t = w_t - w_{t-1}^{\text{drift}}$, linear fee $c^\top |\Delta w_t|$, quadratic temporary impact $\frac{1}{2} \Delta w_t^\top \Lambda \Delta w_t$, and net return $r_t^{\text{net}} = r_t^{\text{gross}} - \text{cost}_t$.

**Reported Metrics (Annualized with $P_Y = 365.0$ default):**
- Gross Sharpe & Net Sharpe ($\frac{\bar{r}}{s_r}\sqrt{P_Y}$),
- Annualized Turnover ($\overline{\|\Delta w_t\|_1} \cdot P_Y$),
- Cost Drag in bps/yr ($\overline{\text{cost}_t} \cdot P_Y \cdot 10^4$, decomposed into linear fee and quadratic impact),
- Net Sharpe Uplift ($\mathrm{Sharpe}_{\text{net}}^{\text{GP}} - \mathrm{Sharpe}_{\text{net}}^{\text{naive}}$), Turnover Reduction Ratio, and Cost Savings (bps/yr).

**Mandatory Validation (`GROUND_TRUTH.md §0.6`):**
- **Bit-for-bit Lookahead Shuffling Invariance:** Arbitrarily mutating or shuffling `asset_returns[t0+1:]` and `factor_alphas_panel[t0+1:]` leaves all weights, turnovers, and net returns on bars $0 \dots t_0$ bit-for-bit unchanged.
- **Shuffled-Label Null Control:** Randomly permuting return rows breaks alpha predictability and collapses Net Sharpe to $\le 0$ / noise.

---

## 6. Safety Boundaries & Verification Matrix

| Requirement | Guarantee / Verification |
|---|---|
| Pure offline math | AST audit verifies zero network, file I/O, subprocess, or signing imports/calls |
| JSON safety | Every dataclass `.to_dict()` passes `json.dumps(..., allow_nan=False)` |
| DARE accuracy | Exact Riccati Frobenius residual `< 1e-9` (target `< 1e-11`), SPD $a, A_{ww}$ |
| Impact monotonicity | Every eigenvalue & mean of $R = (\Lambda + a)^{-1} a$ strictly decreases as $\Lambda$ grows |
| Persistence weighting | Slower-decaying alpha receives strictly larger Aim Portfolio weight than fast alpha |
| Hard pilot caps | `max_coin = 0.05`, `max_gross = 2.0`, `|sum(w)| <= 1e-10` hold on every bar |
| Economic dominance | GP beats Naive Markowitz in turnover, cost drag, and Net Sharpe under HL friction |
| Causal integrity | Bit-for-bit future-mutation invariance + shuffled-label null control |
