# Diamond #13: Multivariate Hawkes Self-Exciting Point-Process Order-Flow & Flash-Crash Contagion Engine Specification

Status: Pending review (`docs/GROUND_TRUTH.md` §5 — research & risk signal specification; strictly offline, deterministic, zero network/disk/signing I/O, places no orders).
Governing mandates: `docs/GROUND_TRUTH.md` (§0.1–§0.4, §5, §6).
Implementation module: `apex/micro/hawkes_contagion_engine.py`
Verification suite: `tests/test_hawkes_contagion_engine.py`

---

## 1. Purpose, Scope & Safety Posture

Standard bar-level volatility and volume indicators react *after* a liquidity cascade has already wiped passive market-making quotes. Order-flow arrivals and liquidation cascades on crypto perpetual venues (Binance USD-M, Hyperliquid, and future Intafaced order books) exhibit intense **self-excitation** (trades triggering further trades on the same side) and **cross-excitation** (lead-venue Binance bursts triggering Hyperliquid trades and cascading forced liquidations).

This specification defines APEX's **Multivariate Exponential Hawkes Contagion Engine** (`apex/micro/hawkes_contagion_engine.py`):

- **Strictly offline & pure:** Uses only Python stdlib, `numpy`, and `scipy.optimize`. Zero network calls, zero filesystem I/O, zero wall-clock reads (`time.time()`), zero signing or order submission.
- **Strictly causal (`GROUND_TRUTH.md` §0.2, §6.1, §6.5):** Every conditional intensity $\lambda_i(t^-)$ uses strictly prior timestamps $t_k < t$. Rolling parameter fits and regime alerts at time $t$ use only events with timestamp $\le t$ (never future events). Modifying, shuffling, or deleting any event strictly after a cutoff $T_{\text{cut}}$ leaves every intensity, parameter fit, regime state, and alert at $t \le T_{\text{cut}}$ bit-for-bit identical.
- **Single clock domain (`GROUND_TRUTH.md` §0.2):** Every `PointEvent` carries a `ts_clock` tag (default `"exch"`). Mixing clock domains within one stream raises `ValueError` immediately.
- **Deterministic & JSON-safe:** Synthetic simulation uses an explicitly seeded `numpy.random.Generator`. Every public dataclass serializes cleanly via `json.dumps(..., allow_nan=False)` with finite values only (no `NaN` or `±Inf`).

---

## 2. Notation, Units & Sign Conventions

Let $\mathbf{N}(t) = (N_1(t), \dots, N_M(t))^\top$ be an $M$-dimensional counting process ($M \ge 1$) observed on $[T_0, T_1]$ with duration $T = T_1 - T_0 > 0$.

Common dimension layouts:
- **Bivariate order-flow ($M = 2$):** `[0: buy_aggressor, 1: sell_aggressor]`.
- **Trivariate cross-venue contagion ($M = 3$):** `[0: binance_trades, 1: hyperliquid_trades, 2: hl_liquidations]`.

| Symbol | Quantity | Units | Domain / Convention |
|---|---|---|---|
| $t_n$ | Event $n$ timestamp (non-decreasing, single clock domain) | seconds ($\text{s}$) | $T_0 \le t_0 \le \dots \le t_{N-1} \le T_1$ |
| $d_n$ | Event $n$ dimension index | dimensionless | $\{0, \dots, M-1\}$ |
| $w_n$ | Event $n$ mark weight (`mark = 1.0` for unmarked Hawkes) | dimensionless | $w_n > 0$ |
| $\mu_i$ | Exogenous baseline intensity of dimension $i$ | $\text{s}^{-1}$ | $\mu_i > 0$ |
| $\alpha_{ij}$ | Instantaneous excitation jump on dim $i$ from a dim $j$ event | $\text{s}^{-1}$ | $\alpha_{ij} \ge 0$ |
| $\beta_{ij}$ | Exponential memory decay rate of $j \to i$ excitation | $\text{s}^{-1}$ | $\beta_{ij} > 0$ |
| $\lambda_i(t^-)$ | Left-continuous predictable conditional intensity of dim $i$ | $\text{s}^{-1}$ | $\lambda_i(t^-) \ge \mu_i > 0$ |
| $\Gamma_{ij}$ | Branching ratio $\alpha_{ij} / \beta_{ij}$ (mean direct offspring in $i$ per $j$ event) | dimensionless | $\Gamma_{ij} \ge 0$ |
| $\rho(\Gamma)$ | Perron-Frobenius spectral radius of $\Gamma$ (endogeneity / criticality index) | dimensionless | $\rho(\Gamma) \ge 0$; stationary iff $\rho(\Gamma) < 1$ |
| $I_{\text{dir}}(t^-)$ | Directional intensity imbalance $(\lambda_{\text{buy}} - \lambda_{\text{sell}})/(\lambda_{\text{buy}} + \lambda_{\text{sell}})$ | dimensionless | $[-1, +1]$ ($>0$ buy-dominated, $<0$ sell-dominated) |

---

## 3. Multivariate Exponential Hawkes Process & Exact $O(N)$ Recursion

### 3.1 Conditional Intensity

The left-continuous predictable intensity vector $\boldsymbol{\lambda}(t^-) \in \mathbb{R}_{>0}^M$ for an $M$-dimensional exponential Hawkes process is:

$$\lambda_i(t^-) = \mu_i + \sum_{j=1}^M \sum_{t_k^j < t} \alpha_{ij}\, w_k\, e^{-\beta_{ij}(t - t_k^j)}, \qquad i \in \{1, \dots, M\},$$

where $w_k = 1$ in the standard unmarked Hawkes process (default `use_marks=False`) and the inner sum ranges strictly over events of dimension $j$ occurring strictly before $t$ ($t_k^j < t$).

### 3.2 Exact $O(N)$ Sufficient-Statistic Recursion

Define the left-continuous and right-continuous kernel sufficient statistics for every pair $(i, j) \in \{1, \dots, M\}^2$:

$$R_{ij}^-(t) = \sum_{t_k^j < t} w_k\, e^{-\beta_{ij}(t - t_k^j)}, \qquad R_{ij}^+(t) = \sum_{t_k^j \le t} w_k\, e^{-\beta_{ij}(t - t_k^j)}.$$

For strictly increasing timestamps $t_0 < t_1 < \dots < t_{N-1}$ with $R_{ij}^-(t_0) = 0$ and $\Delta t_n = t_n - t_{n-1} > 0$:

$$R_{ij}^+(t_{n-1}) = R_{ij}^-(t_{n-1}) + w_{n-1}\mathbf{1}_{d_{n-1} = j},$$
$$R_{ij}^-(t_n) = e^{-\beta_{ij}\Delta t_n}\, R_{ij}^+(t_{n-1}),$$

or equivalently in right-continuous state form (evaluated immediately after each arrival):

$$R_{ij}^+(t_n) = e^{-\beta_{ij}(t_n - t_{n-1})}\, R_{ij}^+(t_{n-1}) + w_n \mathbf{1}_{d_n = j}, \qquad \lambda_i(t_n^-) = \mu_i + \sum_{j=1}^M \alpha_{ij}\, e^{-\beta_{ij}(t_n - t_{n-1})}\, R_{ij}^+(t_{n-1}).$$

**Exact tie-safe batching for simultaneous exchange timestamps ($t_n = t_{n-1}$):**
Grouping the stream into unique strictly increasing timestamps $u_0 < u_1 < \dots < u_{K-1}$ ($K \le N$) with per-timestamp mark sums $W_{k, j} = \sum_{n: t_n = u_k, d_n = j} w_n$ gives:

$$R_{ij}^-(u_0) = 0, \qquad R_{ij}^-(u_k) = e^{-\beta_{ij}(u_k - u_{k-1})} \Big(R_{ij}^-(u_{k-1}) + W_{k-1, j}\Big) \quad (k \ge 1).$$

Every event occurring at timestamp $u_k$ evaluates $\lambda_i(u_k^-) = \mu_i + \sum_{j=1}^M \alpha_{ij} R_{ij}^-(u_k)$, which strictly excludes all events at $u_k$ and matches the naive $O(N^2)$ strict-`< t` double sum to machine precision ($< 10^{-12}$) in $O(K M^2) \le O(N M^2)$ operations.

### 3.3 Exact $O(N)$ Auxiliary Gradient Recursion

To obtain exact analytical derivatives with respect to $\beta_{ij}$ in the same single pass, define:

$$S_{ij}^-(u_k) = -\frac{\partial R_{ij}^-(u_k)}{\partial \beta_{ij}} = \sum_{t_m^j < u_k} w_m (u_k - t_m^j)\, e^{-\beta_{ij}(u_k - t_m^j)}.$$

Since $u_{k-1} - u_{k-1} = 0$, events arriving at $u_{k-1}$ add $0$ to $S_{ij}^+(u_{k-1}) = S_{ij}^-(u_{k-1})$. Expanding $u_k - t_m^j = \Delta u_k + (u_{k-1} - t_m^j)$ with $\Delta u_k = u_k - u_{k-1} > 0$ yields the exact linear recursion:

$$S_{ij}^-(u_0) = 0, \qquad S_{ij}^-(u_k) = e^{-\beta_{ij}\Delta u_k} S_{ij}^-(u_{k-1}) + \Delta u_k\, R_{ij}^-(u_k).$$

---

## 4. Exact Log-Likelihood & Causal Online Parameter Estimation

### 4.1 Closed-Form Log-Likelihood

Conditioned on empty pre-history before $T_0$, the exact log-likelihood on $[T_0, T_1]$ is:

$$\mathcal{L}(\mu, A, B) = \sum_{i=1}^M \left[ \sum_{n : d_n = i} \log \lambda_i(t_n^-) - \int_{T_0}^{T_1} \lambda_i(s)\,ds \right].$$

Integrating each exponential kernel analytically from $t_m$ to $T_1$ yields the exact $O(N)$ compensator:

$$\Lambda_i(T_0, T_1) = \int_{T_0}^{T_1} \lambda_i(s)\,ds = \mu_i (T_1 - T_0) + \sum_{j=1}^M \frac{\alpha_{ij}}{\beta_{ij}} \sum_{m : d_m = j} w_m \Big(1 - e^{-\beta_{ij}(T_1 - t_m)}\Big).$$

Numerically, $1 - e^{-x}$ is computed via $-\operatorname{expm1}(-x)$ to eliminate catastrophic cancellation when $\beta_{ij}(T_1 - t_m) \ll 1$.

### 4.2 Exact Analytical Gradients

Let $N_{k,i}$ be the count of dimension-$i$ events at unique timestamp $u_k$. The exact partial derivatives are:

$$\frac{\partial \mathcal{L}}{\partial \mu_i} = \sum_{k=0}^{K-1} \frac{N_{k,i}}{\lambda_i(u_k^-)} - (T_1 - T_0),$$

$$\frac{\partial \mathcal{L}}{\partial \alpha_{ij}} = \sum_{k=0}^{K-1} \frac{N_{k,i}\, R_{ij}^-(u_k)}{\lambda_i(u_k^-)} - \frac{1}{\beta_{ij}} \sum_{m : d_m = j} w_m \Big(1 - e^{-\beta_{ij}(T_1 - t_m)}\Big),$$

$$\frac{\partial \mathcal{L}}{\partial \beta_{ij}} = -\alpha_{ij} \sum_{k=0}^{K-1} \frac{N_{k,i}\, S_{ij}^-(u_k)}{\lambda_i(u_k^-)} - \alpha_{ij} \sum_{m : d_m = j} w_m\, g'(\beta_{ij}; T_1 - t_m),$$

where $g'(\beta; u) = \frac{u \beta e^{-\beta u} - (1 - e^{-\beta u})}{\beta^2}$ (evaluated via the 4th-order Maclaurin series $u^2(-\tfrac{1}{2} + \tfrac{x}{3} - \tfrac{x^2}{8} + \tfrac{x^3}{30})$ when $x = \beta u < 10^{-5}$).

### 4.3 Well-Conditioned L-BFGS-B Optimization & Constraints

To decouple excitation scale from decay rate and guarantee strict positivity, optimization is performed in $(\mu_i, \Gamma_{ij}, \eta_{ij})$ coordinates where $\alpha_{ij} = \Gamma_{ij} \beta_{ij}$ and $\beta_{ij} = e^{\eta_{ij}}$:

1. **Strict positivity & bounded decay:** $\mu_i \in [\mu_{\min}, \mu_{\max}]$ ($\mu_{\min} > 0$), $\Gamma_{ij} \in [0, \rho_{\max}]$, and $\beta_{ij} \in [\beta_{\min}, \beta_{\max}]$ (preventing Dirac-spike degeneracy $\beta_{ij} \to \infty$ on finite samples).
2. **Globally concave warm-start:** For fixed $B$, $\mathcal{L}(\mu, \Gamma)$ is globally concave in $(\mu, \Gamma)$. Stage 1 runs fast fixed-$B$ L-BFGS-B across a deterministic multi-scale decay grid to locate the global basin of attraction before Stage 2 runs full joint L-BFGS-B over $(\mu, \Gamma, \log B)$.
3. **Stationarity constraint ($\rho(\Gamma) < 1$):** When `enforce_stationarity=True` (default, $\rho_{\max} = 0.995$), a $C^1$ exterior penalty $\tfrac{1}{2}\kappa \max(0, \rho(\Gamma) - \rho_{\text{soft}})^2$ with $\rho_{\text{soft}} = \rho_{\max} - 0.005$ activates strictly above $\rho_{\text{soft}}$ using the exact Perron-Frobenius sensitivity $\partial \rho / \partial \Gamma_{ij} = u_i v_j / (u^\top v)$ (zero bias for all stationary fits with $\rho \le \rho_{\text{soft}}$). If an explosive cascade window still finishes above $\rho_{\max}$, $\Gamma$ is spectrally projected $\Gamma \leftarrow (\rho_{\max}/\rho(\Gamma))\Gamma$ and $\mu$ is re-optimized to preserve exact count balance.

---

## 5. Branching Matrix, Spectral Radius & Contagion Regimes

### 5.1 Branching Matrix & Perron-Frobenius Criticality Index

The branching matrix $\Gamma \in \mathbb{R}_{\ge 0}^{M \times M}$ has entries:

$$\Gamma_{ij} = \frac{\alpha_{ij}}{\beta_{ij}},$$

equal to the expected number of direct dimension-$i$ offspring triggered by a single dimension-$j$ event. By the Perron-Frobenius theorem, its spectral radius

$$\rho(\Gamma) = \max_{k \in \{1,\dots,M\}} |\lambda_k(\Gamma)| \in \mathbb{R}_{\ge 0}$$

is the dominant non-negative real eigenvalue. The process is covariance-stationary if and only if $\rho(\Gamma) < 1$, with exact stationary mean intensity vector:

$$\bar{\boldsymbol{\lambda}} = \mathbb{E}[\boldsymbol{\lambda}(t)] = (I - \Gamma)^{-1} \boldsymbol{\mu}.$$

As $\rho(\Gamma) \to 1^-$, expected cluster size $(I - \Gamma)^{-1}$ diverges — the signature of an endogenous flash-crash or liquidation cascade.

### 5.2 Contagion Regime Classification & Intafaced House MM Defense

| Regime | Condition on $\rho(\Gamma)$ | House MM Spread Multiplier | House MM Action | Toxic-Side Policy |
|---|---|---|---|---|
| `CALM_EXOGENOUS` | $\rho(\Gamma) < 0.50$ | $1.0\times$ | `NORMAL_QUOTING` | `"none"` — normal quoting & carry |
| `ELEVATED_CLUSTERING` | $0.50 \le \rho(\Gamma) < 0.80$ | $1.0 + 2.0 \cdot \dfrac{\rho - 0.50}{0.80 - 0.50} \in [1.0, 3.0)$ | `WIDEN_SPREADS` | `"none"` — widen maker spreads, tighten stops |
| `CRITICAL_CONTAGION` | $\rho(\Gamma) \ge 0.80$ | $3.0\times$ (finite cap) | `PULL_QUOTES` | `"bid"` if $I_{\text{dir}} < -0.15$; `"ask"` if $I_{\text{dir}} > +0.15$; `"both"` otherwise |

The directional intensity imbalance is:

$$I_{\text{dir}}(t^-) = \frac{\lambda_{\text{buy}}(t^-) - \lambda_{\text{sell}}(t^-)}{\lambda_{\text{buy}}(t^-) + \lambda_{\text{sell}}(t^-)} \in [-1, +1],$$

where $\lambda_{\text{buy}} = \sum_{i \in \mathcal{D}_{\text{buy}}} \lambda_i(t^-)$ and $\lambda_{\text{sell}} = \sum_{i \in \mathcal{D}_{\text{sell}}} \lambda_i(t^-)$. Under a sell-side liquidation cascade ($I_{\text{dir}} < -0.15$), resting bids face catastrophic adverse selection, so `toxic_side = "bid"` instructs the House MM to pull bid quotes while keeping defensive spread caps finite.

---

## 6. Cross-Venue Excitation Matrix & Causal Cascade Peak-Decay Fade Detector

### 6.1 Cross-Venue Spillover Attribution

Given external lead-venue dimensions $\mathcal{S}$ (e.g., `[binance_trades]`) and target-venue dimensions $\mathcal{T}$ (e.g., `[hyperliquid_trades, hl_liquidations]`):

1. **Instantaneous Causal Spillover Fraction at $t^-$:**
   With active excitation components $C_{ij}(t^-) = \alpha_{ij} R_{ij}^-(t^-)$:
   $$\Phi_{\mathcal{S} \to \mathcal{T}}^{\text{inst}}(t^-) = \frac{\sum_{i \in \mathcal{T}} \sum_{j \in \mathcal{S}} C_{ij}(t^-)}{\sum_{i \in \mathcal{T}} \lambda_i(t^-)} \in [0, 1].$$
2. **Direct One-Step Branching Spillover Matrix (stationary $\rho(\Gamma) < 1$):**
   $$D_{ij} = \frac{\Gamma_{ij} \bar{\lambda}_j}{\bar{\lambda}_i}, \qquad \frac{\mu_i}{\bar{\lambda}_i} + \sum_{j=1}^M D_{ij} = 1.$$
3. **Total Multi-Hop (Neumann-Series) Root-Ancestor Attribution Matrix:**
   With resolvent $Q = (I - \Gamma)^{-1} = \sum_{k=0}^\infty \Gamma^k$:
   $$M_{ij}^{\text{root}} = \frac{Q_{ij} \mu_j}{\bar{\lambda}_i}, \qquad \sum_{j=1}^M M_{ij}^{\text{root}} = 1,$$
   giving the exact steady-state share of target-venue activity triggered (directly or via multi-hop chains such as `binance_trades -> hyperliquid_trades -> hl_liquidations`) by external-venue exogenous bursts:
   $$\Phi_{\mathcal{S} \to \mathcal{T}}^{\text{eq}} = \frac{\sum_{i \in \mathcal{T}} \sum_{j \in \mathcal{S} \setminus \{i\}} Q_{ij} \mu_j}{\sum_{i \in \mathcal{T}} \bar{\lambda}_i} \in [0, 1].$$

### 6.2 Causal Cascade Peak-Decay Contrarian Entry Detector

Fading a liquidation cascade *during* supercritical self-excitation catches a falling knife; optimal contrarian entry occurs strictly *after* dominant cascade intensity peaks and decays while criticality drops below threshold. The detector operates as a strictly causal finite-state tracker:

1. **Episode activation & causal peak tracking:** Whenever $\rho(t) \ge \rho_{\text{crit}}$ (`CRITICAL_CONTAGION`), activate an episode (if inactive), assign `cascade_direction = "sell"` if $\lambda_{\text{sell}}(t^-) \ge \lambda_{\text{buy}}(t^-)$ else `"buy"`, and monotonically track running causal maximum $\lambda_{\text{dom}}^{\text{peak}}(t) = \max_{s \in [t_{\text{start}}, t]} \lambda_{\text{dom}}(s^-)$ and its attainment timestamp $t_{\text{peak}}$. While $\rho(t) \ge \rho_{\text{crit}}$, `post_cascade_fade_ready` is strictly `False`.
2. **Fade-readiness trigger:** When an episode is active and ALL of the following hold causally at $t$:
   - Criticality has subsided: $\rho(t) < \rho_{\text{fade}}$ (default $\rho_{\text{fade}} = \rho_{\text{crit}} = 0.80$),
   - Strictly past peak: $t > t_{\text{peak}}$ and $t - t_{\text{peak}} \le W_{\text{fade}}$ (default $W_{\text{fade}} = 2 \cdot \text{window\_s}$ so the cascade burst can roll cleanly out of the estimation window before timeout),
   - Substantial intensity decay: $\lambda_{\text{dom}}(t^-) / \lambda_{\text{dom}}^{\text{peak}} \le \theta_{\text{decay}}$ (default $\theta_{\text{decay}} = 0.50$),
   emit `post_cascade_fade_ready = True` with contrarian `fade_direction = "long"` (after a sell-off cascade) or `"short"` (after a buy squeeze), plus a `POST_CASCADE_FADE_READY` `ContagionRegimeAlert`.
3. **Episode expiration:** Once $t - t_{\text{peak}} > W_{\text{fade}}$ without re-entering criticality, reset the episode so historical cascades expire cleanly.

---

## 7. Causal Rolling Stream Evaluation Protocol

`evaluate_contagion_stream_causal(events, window_s=300.0, ...)` evaluates on a strictly past-anchored schedule:
- When `eval_timestamps` is omitted, evaluation timestamps are $t_{\text{eval}, k} = t_0 + W_{\min} + k \cdot \Delta_{\text{refit}}$ for $k = 0, 1, \dots$ while $t_{\text{eval}, k} \le t_{N-1}$, where $t_0 = \text{events}[0].\text{ts}$, $W_{\min} = \min(\text{window\_s}, 60.0)$, and $\Delta_{\text{refit}} = \max(1.0, \text{window\_s} / 20.0)$ (all configurable).
- At each $t_{\text{eval}}$, the rolling window slices strictly events with $\max(t_0, t_{\text{eval}} - \text{window\_s}) \le t_m \le t_{\text{eval}}$, fits $(\hat{\mu}, \hat{A}, \hat{B})$ causally on $[w_{\text{start}}, t_{\text{eval}}]$, and computes $\boldsymbol{\lambda}(t_{\text{eval}}^-)$ strictly over events with $t_m < t_{\text{eval}}$.
- No global statistic, final timestamp, or future event is ever read before its timestamp arrives.

---

## 8. Verification Plan & Research Governance

Per `docs/GROUND_TRUTH.md` (§5, §6), offline verification requires:
1. Exact $O(N)$ recursive vs $O(N^2)$ brute-force log-likelihood agreement to $< 10^{-10}$ (distinct and simultaneous timestamps, 1D/2D/3D).
2. Exact analytical gradient vs numerical finite-difference verification ($< 10^{-6}$).
3. Ogata thinning simulator determinism and stationary mean intensity $(I-\Gamma)^{-1}\mu$ agreement.
4. MLE recovery of planted $\mu$, $\rho(\Gamma)$, and cross-venue spillover on both low-branching calm ($\rho \approx 0.25$) and high-branching clustered ($\rho \approx 0.78$) paths.
5. End-to-end synthetic flash-crash liquidation cascade test verifying `CALM_EXOGENOUS` $\to$ `CRITICAL_CONTAGION` (`PULL_QUOTES`, `3.0x`, `toxic_side="bid"`) $\to$ post-cascade decay (`post_cascade_fade_ready=True`, `fade_direction="long"`).
6. Bit-for-bit lookahead shuffling invariance (`GROUND_TRUTH.md` §6.5) on both `compute_hawkes_intensities_causal` and `evaluate_contagion_stream_causal`, plus mixed-clock rejection.
7. Strict `json.dumps(..., allow_nan=False)` serialization check and AST purity audit confirming zero network, disk, signing, or wall-clock calls.

This module is strictly offline research/risk infrastructure. Connecting it to any live quoting or execution loop requires separate registration, forward evidence, and explicit owner authorization.
