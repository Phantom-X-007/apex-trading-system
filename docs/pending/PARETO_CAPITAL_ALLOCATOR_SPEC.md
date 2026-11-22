# APEX Diamond #16 — Multi-Objective NSGA-II Pareto Capital Allocator & Diversification-Frontier Optimizer Specification

- **Status:** Pending spec (offline pure-math capital allocation module; zero live execution, zero network, zero disk I/O).
- **Owned implementation:** `apex/fund/pareto_capital_allocator.py`
- **Owned tests:** `tests/test_pareto_capital_allocator.py`
- **Ground-truth references:** `docs/GROUND_TRUTH.md` (§0, §1, §2, §4, §6), `apex/risk/stress_engine.py`, `docs/pending/PORTFOLIO_STRESS_VAR_SPEC.md`.

---

## 1. Purpose & Institutional Motivation

Single-objective capital allocators (such as unconstrained Max-Sharpe mean-variance optimization) suffer from severe error maximization: they concentrate capital into whichever sleeve had the highest historical point-estimate Sharpe ratio, creating brittle portfolios with extreme left-tail crash exposure (99% CVaR / Max Drawdown), excessive turnover fee drag, and low effective factor diversification (often collapsing to $\text{ENB} \approx 1\text{--}2$ independent bets). Conversely, naive $1/N$ equal-weight allocation ignores sleeve alpha quality, volatility heterogeneity, pairwise correlations, and turnover cost asymmetry.

**Diamond #16** formulates APEX's multi-sleeve hedge fund capital allocation problem as an exact **4-objective constrained Pareto frontier optimization**, solved deterministically via **Deb et al. (2002) NSGA-II** with exact simplex/box/group-cap feasibility projection at every generation, **Meucci (2009) Principal-Component Effective Number of Bets (ENB)**, an automated **Utopia Knee-Point Selector**, and a **Regime-Conditioned Frontier Selector** (`CALM_CARRY`, `TRENDING`, `STRESS_DEFENSIVE`).

---

## 2. Conventions, Units, Sign Rules & Purity Mandates

- **Return convention (`GROUND_TRUTH.md` §2):** Arithmetic period return matrix $R \in \mathbb{R}^{T \times N}$ for chronological closed bars $t \in \{0, \dots, T-1\}$ and sleeves $i \in \{0, \dots, N-1\}$. Bars are labeled by open time and usable strictly at or after close.
- **Annualization:** Crypto 24/7 venues annualize at $A = 365$ calendar days per year ($\sqrt{A}$ volatility / Sharpe scaling; configurable via `ParetoConfig.periods_per_year`).
- **Capital weights:** Long-only sleeve capital allocation vector $w \in \mathbb{R}_{\ge 0}^N$, representing fractional allocation of fund equity to each strategy sleeve.
- **Cost & funding sign conventions (`GROUND_TRUTH.md` §1.1):**
  - `cost_per_turnover_bp` $\ge 0$: one-way trading fee + slippage cost in basis points (`1 bp = 1e-4`; default `10.0 bp` consistent with HL `4.5 bp` taker + `~5.5 bp` slippage).
  - `annual_turnover` $\ge 0$: intrinsic annualized one-way turnover multiple of the sleeve (e.g. `12.0` = `12x` capital per year).
  - `borrow_funding_annual_bp`: annualized net borrow / margin financing cost in bps/yr (positive = financing drag; negative = net carry rebate).
- **Loss sign convention:** Positive-loss convention $L_t = -r_{p,t}^{\text{net}}$ so positive $\text{CVaR}_{0.99}$ denotes a fractional tail loss (identical to `apex/risk/stress_engine.py`).
- **Causality (`GROUND_TRUTH.md` §0.2, §6.1, §6.5):** In walk-forward evaluation, weights computed at the close of bar $t$ depend exclusively on observations $R_{s..t}$ ($s \le t$) and are executed on bar $t+1$ (`shift(1)`). Perturbing any future bar $> t_0$ must leave all weights, returns, equity curve values, and rebalance decisions at indices $\le t_0$ bit-for-bit identical.
- **Runtime purity & determinism:** Pure Python standard library + `numpy` only (zero `scipy`, zero `pandas`, zero network, zero disk I/O, zero signing, zero wall-clock calls). All randomness flows exclusively through `numpy.random.default_rng(seed)`. Every public serialized output satisfies strict `json.dumps(..., allow_nan=False)`.

---

## 3. Four Simultaneous Institutional Objectives

For any feasible weight vector $w \in \mathcal{C} \subset \mathbb{R}_{\ge 0}^N$, sleeve specifications $\{S_i\}_{i=1}^N$, optional prior weights $w^{\text{prev}}$, and rebalance holding horizon $H_{\text{rebal}}$ (default `21` bars):

### 3.1 Turnover & Financing Cost Accounting (Objective $f_3$ — MINIMIZE)

1. **Intrinsic sleeve turnover drag (bps/yr):**
   $$D_{\text{intrinsic}}(w) = \sum_{i=1}^N w_i \cdot \text{annual\_turnover}_i \cdot \text{cost\_per\_turnover\_bp}_i$$
2. **Annualized portfolio rebalance transition drag (bps/yr):**
   When $w^{\text{prev}}$ is supplied (with per-sleeve reallocation cost $c_i^{\text{rebal}} = \text{rebalance\_cost\_bp}_i$ defaulting to $\text{cost\_per\_turnover\_bp}_i$):
   $$D_{\text{rebal}}(w, w^{\text{prev}}) = \frac{A}{H_{\text{rebal}}} \sum_{i=1}^N \left|w_i - w_i^{\text{prev}}\right| c_i^{\text{rebal}}$$
   When $w^{\text{prev}}$ is `None`, $D_{\text{rebal}} = 0$.
3. **Objective $f_3(w)$ — Annualized Portfolio Turnover Drag (bps/yr, MINIMIZE):**
   $$f_3(w) = D_{\text{turn}}(w) = D_{\text{intrinsic}}(w) + D_{\text{rebal}}(w, w^{\text{prev}}) \ge 0$$
4. **Annualized borrow/carry financing drag (bps/yr):**
   $$D_{\text{borrow}}(w) = \sum_{i=1}^N w_i \cdot \text{borrow\_funding\_annual\_bp}_i$$
5. **Per-period net portfolio return series ($t = 0, \dots, T-1$):**
   $$c_{\text{period}}(w) = \frac{(D_{\text{turn}}(w) + D_{\text{borrow}}(w)) \times 10^{-4}}{A}$$
   $$r_{p,t}^{\text{net}}(w) = \sum_{i=1}^N w_i r_{t,i} - c_{\text{period}}(w)$$

### 3.2 Net Annualized Sharpe Ratio (Objective $f_1$ — MAXIMIZE)

Let $\hat{\mu}_{\text{net}} = \frac{1}{T}\sum_{t=0}^{T-1} r_{p,t}^{\text{net}}(w)$, sample standard deviation $\hat{\sigma}_{\text{net}} = \sqrt{\frac{1}{T-1}\sum_{t=0}^{T-1}(r_{p,t}^{\text{net}}(w) - \hat{\mu}_{\text{net}})^2}$, and per-period risk-free rate $r_{f,\text{period}} = r_f^{\text{annual}} / A$ (default `0.0`):

$$f_1(w) = \text{Sharpe}_{\text{net}}(w) = \begin{cases} \dfrac{\hat{\mu}_{\text{net}} - r_{f,\text{period}}}{\hat{\sigma}_{\text{net}}}\sqrt{A} & \text{if } \hat{\sigma}_{\text{net}} > 10^{-12} \\ 0.0 & \text{otherwise} \end{cases}$$

Compounded **Net CAGR** is also reported on the bankruptcy-floored equity curve $E_0 = 1$, $E_{t+1} = \max(0, E_t(1 + r_{p,t}^{\text{net}}))$:
$$\text{CAGR}_{\text{net}}(w) = \begin{cases} E_T^{A/T} - 1 & \text{if } E_T > 0 \\ -1.0 & \text{if } E_T = 0 \end{cases}$$

### 3.3 Historical 99% Tail CVaR + Max Drawdown Blend (Objective $f_2$ — MINIMIZE)

1. **Exact Discrete Historical 99% Tail CVaR (Acerbi–Tasche 2002):**
   On sorted net period losses $L_{(1)} \le \dots \le L_{(T)}$ where $L_t = -r_{p,t}^{\text{net}}(w)$, at confidence level $\alpha = 0.99$, let $M = (1-\alpha)T$, $m = \lfloor M \rfloor$, $\delta = M - m \in [0, 1)$:
   $$\text{CVaR}_{0.99}(w) = \begin{cases} L_{(T)} & \text{if } m = 0 \\ \dfrac{\sum_{j=T-m+1}^{T} L_{(j)} + \delta \cdot L_{(T-m)}}{M} & \text{if } m \ge 1 \end{cases}$$
2. **Historical Peak-to-Trough Max Drawdown:**
   Using $E_0 = 1$, $\text{Peak}_t = \max_{0 \le s \le t} E_s$:
   $$\text{MaxDD}(w) = \max_{0 \le t \le T} \left(1 - \frac{E_t}{\text{Peak}_t}\right) \in [0, 1]$$
3. **Objective $f_2(w)$ — Commensurable Tail Risk Blend (MINIMIZE):**
   With blend weight $\omega_{\text{cvar}} \in [0, 1]$ (default `0.50`) and CVaR horizon scaling $H_{\text{tail}} > 0$ (default `21.0` bars, scaling 1-bar tail loss to monthly-equivalent magnitude commensurable with MaxDD):
   $$f_2(w) = \omega_{\text{cvar}} \cdot \left(\text{CVaR}_{0.99}(w)\,\sqrt{H_{\text{tail}}}\right) + (1 - \omega_{\text{cvar}}) \cdot \text{MaxDD}(w)$$

### 3.4 Meucci (2009) Effective Number of Uncorrelated Bets (Objective $f_4$ — MAXIMIZE)

Let $\hat{\Sigma} \in \mathbb{R}^{N \times N}$ be the symmetric positive semi-definite sleeve covariance matrix (by default estimated purely in-sample via pure-NumPy Ledoit–Wolf 2004 analytical shrinkage toward the scaled identity target, or supplied explicitly):

1. Compute the orthonormal spectral decomposition $\hat{\Sigma} = E \Lambda E^T$, where $E = [e_1, \dots, e_N]$ ($E^T E = I_N$) and $\Lambda = \text{diag}(\lambda_1, \dots, \lambda_N)$ with $\lambda_k \ge 0$.
   - *Degenerate diagonal invariance guard:* when $\|\hat{\Sigma} - \text{diag}(\hat{\Sigma})\|_F \le 10^{-14} \max(1, \|\hat{\Sigma}\|_F)$, use the canonical eigenbasis $E = I_N$ directly so degenerate equal-variance diagonal matrices never suffer arbitrary LAPACK basis rotation.
2. Principal-component exposures: $\tilde{w} = E^T w$.
3. Variance-contribution shares (Meucci diversification distribution):
   $$p_k = \frac{\tilde{w}_k^2 \lambda_k}{\sum_{j=1}^N \tilde{w}_j^2 \lambda_j} = \frac{\tilde{w}_k^2 \lambda_k}{w^T \hat{\Sigma} w}, \qquad p_k \ge 0, \quad \sum_{k=1}^N p_k = 1$$
4. **Objective $f_4(w)$ — Effective Number of Bets (MAXIMIZE):**
   $$\text{ENB}(w, \hat{\Sigma}) = \exp\!\left( -\sum_{k : p_k > 0} p_k \ln p_k \right) \in [1.0,\; N]$$
   (For zero-weight portfolios $w = \mathbf{0}$, $\text{ENB} = 0.0$; for positive-weight zero-variance degenerate portfolios, $\text{ENB} = 1.0$.)

**Exact mathematical identities guaranteed:**
- **Single-sleeve concentration (uncorrelated / diagonal $\Sigma$):** $w = e_i \implies p_i = 1 \implies \text{ENB} = 1.0$.
- **Maximum diversification:** $w = \frac{1}{N}\mathbf{1}_N$ with $\Sigma = \sigma^2 I_N$ (or inverse-vol $w_i \propto 1/\sigma_i$ with diagonal $\Sigma$) $\implies p_k = \frac{1}{N}\;\forall k \implies \text{ENB} = N$.
- **Positive scale invariance:** $\text{ENB}(c w, \Sigma) = \text{ENB}(w, \Sigma)$ for every $c > 0$.

### 3.5 Canonical Minimization Vector

Internally, NSGA-II minimizes the 4-vector:
$$\mathbf{J}(w) = \begin{bmatrix} -f_1(w) \\ f_2(w) \\ f_3(w) \\ -f_4(w) \end{bmatrix} = \begin{bmatrix} -\text{net\_sharpe}(w) \\ \text{tail\_risk\_score}(w) \\ \text{turnover\_drag\_bp}(w) \\ -\text{enb}(w) \end{bmatrix}$$

Candidate $a$ **Pareto-dominates** $b$ ($a \prec b$) iff $J_m(a) \le J_m(b)\;\forall m \in \{1..4\}$ and $\exists m: J_m(a) < J_m(b)$.

---

## 4. Hard Institutional Constraints & Exact Feasibility Projection

Every candidate in every generation is projected onto the closed convex institutional constraint polytope:
$$\mathcal{C} = \left\{ w \in \mathbb{R}^N \;\middle|\; l_i \le w_i \le u_i,\; G_{\min} \le \sum_{i=1}^N w_i \le G_{\max},\; \sum_{i \in C_g} w_i \le U_g \;\forall g,\; \sum_{i \in V_h} w_i \le W_h \;\forall h \right\}$$
where:
- $l_i = \max(0.0,\; \text{spec}_i.\text{min\_weight})$,
- $u_i = \min(w_{\max}^{\text{sleeve}},\; \text{spec}_i.\text{max\_weight})$,
- $G_{\max} = w_{\max}^{\text{gross}}$,
- Default capital deployment target $G^* = \min(1.0,\; G_{\max},\; \text{max\_feasible\_sum})$ with $G_{\min} = G^*$ (exact fully-invested capped simplex unless the caller explicitly lowers `min_gross_weight < target_gross`, preventing degenerate shrinkage to $w \to \mathbf{0}$ under scale-invariant Sharpe/ENB).
- Optional per-category caps $U_g$ (`category_caps`) and per-venue caps $W_h$ (`venue_caps`).

### 4.1 Exact Piecewise-Linear Box-Simplex Projector ($O(N \log N)$)
Without group caps, Euclidean projection of $y \in \mathbb{R}^N$ onto $\{l_i \le w_i \le u_i,\; G_{\min} \le \sum w_i \le G_{\max}\}$ solves the strictly decreasing piecewise-linear KKT equation:
$$\phi(\tau) = \sum_{i=1}^N \text{clip}(y_i - \tau,\; l_i,\; u_i) = G_{\text{target}}$$
by sorting the $2N$ breakpoints $\{y_i - u_i, y_i - l_i\}$, binary-searching the unique containing interval $[b_k, b_{k+1}]$, and applying exact linear interpolation (machine precision $\le 10^{-15}$).

### 4.2 Dykstra Alternating Projection for Category & Venue Caps
When `category_caps` and/or `venue_caps` are active, Dykstra's alternating projection cycles across the global box-simplex projector and the disjoint per-category and per-venue box-ball projectors with the Birgin–Raydan (2005) primal + dual-increment convergence criterion (`tol = 1e-13`), followed by a top-down feasibility polish guaranteeing all hard caps hold within $\le 10^{-12}$ (two orders of magnitude tighter than the `1e-10` verification bar).

---

## 5. Deterministic Seeded NSGA-II Solver & Frontier Selectors

### 5.1 Core NSGA-II Loop (Deb et al. 2002)
1. **Institutional + Dirichlet Seeded Initialization ($P_0$):**
   Deterministic inclusion of key reference portfolios projected onto $\mathcal{C}$:
   - Uniform $1/N$ equal-weight portfolio (guarantees by elitism that NO solution on the final `pareto_front` is ever dominated by feasible $1/N$),
   - Inverse-volatility portfolio ($w_i \propto 1/\hat{\sigma}_i$),
   - Minimum-turnover portfolio (and `prev_weights` when provided),
   - Single-sleeve / top-Sharpe vertex seeds,
   - Regularized mean-variance ridge sweeps across risk aversions $\gamma \in \{0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 25.0\}$,
   - Seeded Dirichlet draws across $\alpha \in \{0.2, 0.5, 1.0, 3.0\}$ filling the remaining `population_size` slots.
2. **Fast Non-Dominated Sorting ($O(M P^2)$):** Exact vectorized Deb et al. (2002) dominance peeling producing ordered fronts $F_0, F_1, \dots$.
3. **Crowding Distance:** Per-front normalized neighbor perimeter distance in objective space; extreme boundary solutions receive $+\infty$ internally (capped cleanly to finite `MAX_CROWDING_DISTANCE = 1e6` + `is_boundary = True` in JSON-safe `PortfolioCandidate`).
4. **Variation Operators (seeded `np.random.default_rng(seed)`):**
   - Binary tournament selection using crowded-comparison operator $\prec_n$,
   - Simulated Binary Crossover (SBX, `crossover_prob = 0.90`, $\eta_c = 15.0$),
   - Bounded Polynomial Mutation (`mutation_prob = 1/N`, $\eta_m = 20.0$),
   - Immediate exact projection onto $\mathcal{C}$ for every child.
5. **Elitist Environmental Selection ($R_t = P_t \cup Q_t \to P_{t+1}$):**
   Weight deduplication ($L_1 < 10^{-9}$) + non-dominated front fill + crowding-distance truncation on the splitting front.

### 5.2 Utopia Knee-Point Selector (`select_knee_portfolio`)
Normalize each frontier objective $J_m^{(j)}$ onto $[0, 1]$ using frontier min/max (Utopia $= \mathbf{0}$, Nadir $= \mathbf{1}$):
$$\tilde{J}_m^{(j)} = \frac{J_m^{(j)} - J_m^{\min}}{\max(J_m^{\max} - J_m^{\min},\; 10^{-12})}$$
Select the Pareto knee minimizing Euclidean distance to Utopia:
$$j_{\text{knee}} = \arg\min_{j \in F_0} \sqrt{\sum_{m=0}^3 \left(\tilde{J}_m^{(j)}\right)^2}$$

### 5.3 Regime-Conditioned Frontier Selector (`select_regime_portfolio`)
Selects the optimal operating point along the **same non-dominated Pareto surface** for each market regime via weighted Utopia distance $\sqrt{\sum_{m=0}^3 \omega_m (\tilde{J}_m^{(j)})^2}$:

| Regime | $\omega_{\text{sharpe}}$ | $\omega_{\text{tail}}$ | $\omega_{\text{turn}}$ | $\omega_{\text{enb}}$ | Institutional Mandate |
|---|---:|---:|---:|---:|---|
| `CALM_CARRY` | 0.25 | 0.20 | 0.30 | 0.25 | Balanced carry harvesting with low fee drag & high diversification |
| `TRENDING` | 0.70 | 0.10 | 0.10 | 0.10 | Tilt up the frontier toward higher Net Sharpe during persistent trends |
| `STRESS_DEFENSIVE` | 0.05 | 0.70 | 0.05 | 0.20 | Capital preservation: aggressively minimize 99% CVaR + MaxDD & keep high ENB |

---

## 6. Strictly Causal Walk-Forward Evaluation (`simulate_pareto_walkforward_causal`)

- **Expanding or Rolling Window:** At rebalance close bar $t \in \{t_{\text{start}}, t_{\text{start}} + k \cdot \Delta_{\text{rebal}}\}$ (where $t_{\text{start}} = \text{min\_train\_bars} - 1$), extract strictly past data $R[\text{start} : t + 1]$ (`start = 0` for expanding, `max(0, t - W + 1)` for rolling window $W$).
- **Deterministic Step Seed:** `step_seed = config.seed + t` (independent of total series length $T$ and all future data).
- **Lagged Execution (`shift(1)`):** Weights decided at close of bar $t$ become active on bar $t+1$ through the next rebalance bar. Realized net return on active bar $s$:
  $$r_s^{\text{oos}} = w_s^T r_s - \frac{\sum_i w_{s,i}(\text{annual\_turnover}_i \cdot c_i + b_i) \times 10^{-4}}{A} - \sum_i |w_{s,i} - w_{s-1,i}| c_i^{\text{rebal}} \times 10^{-4}$$
- **Matched Causal Benchmarks:** Simultaneously evaluates `equal_weight` ($1/N$ feasible benchmark), `max_sharpe` (Max-Sharpe-Only corner from the exact same causal Pareto frontier), `min_cvar`, and `max_enb` on the exact same out-of-sample period and cost model.

---

## 7. Acceptance & Verification Checks (`tests/test_pareto_capital_allocator.py`)

1. **Meucci ENB identities:** Concentrated single-sleeve gives `ENB == 1.0`; uncorrelated equal-vol equal-weight $N$ sleeves gives `ENB == N`; inverse-vol heterogeneous diagonal gives `ENB == N`; positive scale invariance; non-PSD & NaN rejection.
2. **NSGA-II primitives & Pareto optimality:** Exact multi-front sorting and crowding distance; ZERO solutions on `pareto_front` are dominated by any other frontier point, any candidate in the final population, or uniform `1/N`.
3. **Hard institutional constraints:** `w >= 0`, `w_i <= max_sleeve_weight`, `sum(w) <= max_gross_weight`, plus category and venue caps satisfied to `< 1e-10` on EVERY Pareto solution.
4. **Bit-for-bit determinism:** Identical `seed` produces bit-for-bit identical frontiers, weights, objectives, knee portfolio, and Terminal JSON payload.
5. **Institutional frontier geometry:** Knee portfolio achieves strictly lower `tail_cvar_99` and higher `enb` than the brittle `max_sharpe_portfolio` corner while beating `equal_weight_benchmark` on `net_sharpe`; `STRESS_DEFENSIVE` lowers tail risk vs `TRENDING`.
6. **Mandatory `GROUND_TRUTH.md §0.6` lookahead shuffling invariance:** Scrambling all rows $> t_0$ leaves `weights_history[:t0+1]`, `oos_returns[:t0+1]`, `equity_curve[:t0+1]`, benchmarks, and rebalance decisions $\le t_0$ bit-for-bit identical across multiple cutoffs, window modes, and selectors.
7. **JSON-safety & AST purity:** Strict `json.dumps(..., allow_nan=False)` across every public payload; AST audit confirming pure stdlib + `numpy` only with zero network, signing, wall-clock, or disk I/O imports/calls.
