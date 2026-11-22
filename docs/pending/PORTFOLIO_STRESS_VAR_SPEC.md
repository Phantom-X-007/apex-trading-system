# APEX Institutional Portfolio Risk, Stress-Testing, VaR/CVaR & Multi-Sleeve Capital Allocator Specification

- **Status:** Pending spec (offline pure-math module; no live execution or order-path wiring).
- **Owned implementation:** `apex/risk/stress_engine.py`
- **Owned tests:** `tests/test_stress_engine.py`
- **Ground-truth references:** `docs/GROUND_TRUTH.md` (§0, §1, §2, §4, §6), `apex/risk/governor.py`, `apex/adl.py`.

---

## 1. Conventions, Units & Causality Mandates

### 1.1 Return, Sign, and Time Conventions
- **Return definition:** Simple (arithmetic) period return $r_t = (P_t - P_{t-1}) / P_{t-1}$ in fractional units (e.g., `-0.05` = `-5%`).
- **Bar labeling & clock:** Naive UTC, daily bars cut at 00:00 UTC (`GROUND_TRUTH.md` §2). Annualization for 24/7 crypto venues uses $A = 365$ calendar days ($\sqrt{365}$ volatility scaling).
- **Loss convention for VaR / CVaR:** Institutional positive-loss convention. Define the period loss random variable $L_t = -r_t$. A positive VaR/CVaR value denotes a fractional portfolio loss (e.g. $\text{VaR}_{0.99} = 0.08$ represents an 8% loss at the 99% confidence level). Dollar equivalents scale linearly by current equity $E_0 > 0$: $\text{VaR}_{\$} = E_0 \cdot \text{VaR}$.
- **Position notional convention:** Signed USD notional $N_i$ ($N_i > 0$ long, $N_i < 0$ short). Portfolio weight $w_i = N_i / E_0$.
  - Gross exposure: $G(w) = \sum_{i=1}^p |w_i|$.
  - Net exposure: $\text{Net}(w) = \sum_{i=1}^p w_i$.
  - Post-shock unsigned notional under fractional price shock $s_i > -1$:
    $$|N_i'| = |N_i| \cdot \max(0, 1 + s_i)$$
    which holds identically for linear perpetual longs and shorts ($|q_i| P_i(1 + s_i)$).
- **Funding sign convention (`GROUND_TRUTH.md` §1.1):** Published per-interval rate $f$; a **long pays** $f \cdot N_i$ when $f > 0$ and a **short receives**; equivalently:
  $$\text{PnL}_{\text{funding}, i} = -N_i \cdot f_{\text{hourly}} \cdot H$$
  over a stress horizon of $H$ hours.
- **Causal integrity (`GROUND_TRUTH.md` §6.1):** Every volatility state $\sigma_{t|t}$ and rolling risk estimate at index $t$ is a pure function of $r_{0..t}$ only. Modifying any future return $r_s$ ($s > t$) MUST leave all outputs at indices $\le t$ bit-for-bit unchanged.
- **Serialization & purity:** Pure Python stdlib + `numpy`/`scipy` only. Zero network calls, zero disk I/O, zero wall-clock reads. All non-matrix public outputs are strictly finite JSON-safe primitives (`float`, `int`, `bool`, `str`, `list`, `dict`, `None`) with zero `NaN` or `±Inf`.

---

## 2. Value-at-Risk (VaR) & Expected Shortfall (CVaR) Engine

Given chronological finite returns $r_0, \dots, r_{T-1}$ ($T \ge 1$) and confidence levels $\alpha \in (0, 1)$ (default `(0.95, 0.99)`), let $L_t = -r_t$. Any `NaN` or `±Inf` input raises `ValueError`.

For every estimator and every $\alpha \in (0, 1)$, two hard mathematical invariants hold:
1. **Tail coherence / dominance:** $\text{VaR}_\alpha \le \text{CVaR}_\alpha$.
2. **Confidence monotonicity:** $\alpha_1 < \alpha_2 \implies \text{VaR}_{\alpha_1} \le \text{VaR}_{\alpha_2}$ and $\text{CVaR}_{\alpha_1} \le \text{CVaR}_{\alpha_2}$.

### 2.1 Zero-Variance & Short-Series Edge Cases
- If $T = 1$ or $\max_t r_t - \min_t r_t = 0$ (zero variance, constant return $c$): all four estimators return $\text{VaR}_\alpha = \text{CVaR}_\alpha = -c$ with $\hat{\sigma} = 0$, skewness $S = 0$, excess kurtosis $K = 0$.
- If $T < 3$: sample skewness defaults to $0.0$; if $T < 4$: sample excess kurtosis defaults to $0.0$ (Cornish-Fisher gracefully reduces to Parametric Normal).

### 2.2 Historical Simulation VaR & Exact Discrete CVaR
Let $L_{(1)} \le L_{(2)} \le \dots \le L_{(T)}$ be the sorted sample losses.
- **Historical VaR:** Linear empirical quantile at $\alpha$:
  $$\text{VaR}_\alpha^{\text{Hist}} = Q_\alpha^{\text{linear}}(L)$$
- **Historical CVaR (Acerbi–Tasche 2002 exact integral):**
  $$\text{CVaR}_\alpha^{\text{Hist}} = \frac{1}{1-\alpha}\int_\alpha^1 L_{(\lceil uT \rceil)}\,du = \frac{\sum_{j=T-m+1}^{T} L_{(j)} + \delta \cdot L_{(T-m)}}{(1-\alpha)T}$$
  where $m = \lfloor (1-\alpha)T \rfloor$ and $\delta = (1-\alpha)T - m \in [0, 1)$.
  By exact integration of the upper tail mass, $\text{CVaR}_\alpha^{\text{Hist}} \ge \text{VaR}_\alpha^{\text{Hist}}$ holds for all $T \ge 1$ and all $\alpha \in (0, 1)$.

### 2.3 Parametric Normal VaR & CVaR
Let $\hat{\mu}_r = \frac{1}{T}\sum_{t=0}^{T-1} r_t$, $\hat{\sigma} = \sqrt{\frac{1}{T-1}\sum_{t=0}^{T-1}(r_t - \hat{\mu}_r)^2}$ (for $T \ge 2$), $\hat{\mu}_L = -\hat{\mu}_r$, and $z_\alpha = \Phi^{-1}(\alpha)$ with standard normal PDF $\phi(z)$.
$$\text{VaR}_\alpha^{\text{Norm}} = \hat{\mu}_L + \hat{\sigma}\,z_\alpha, \qquad \text{CVaR}_\alpha^{\text{Norm}} = \hat{\mu}_L + \hat{\sigma}\,\frac{\phi(z_\alpha)}{1-\alpha}$$
By the Mills ratio inequality $\phi(z)/(1-\Phi(z)) > z$ for all $z \in \mathbb{R}$, $\text{CVaR}_\alpha^{\text{Norm}} \ge \text{VaR}_\alpha^{\text{Norm}}$ strictly for $\hat{\sigma} > 0$.

### 2.4 Cornish-Fisher (Modified) VaR & CVaR
Let $S_r$ be Fisher's bias-adjusted sample skewness ($T \ge 3$) and $K_r$ be Fisher's bias-adjusted sample excess kurtosis ($T \ge 4$, normal $= 0$) of returns $r$. Transforming to the loss variable $L = -r$:
$$S_L = -S_r, \qquad K_L = K_r$$
Note that crash-prone returns ($S_r < 0$) yield positively skewed losses ($S_L > 0$), increasing right-tail loss quantiles.

The 4th-order Cornish-Fisher quantile polynomial is:
$$g(z; S_L, K_L) = z + \frac{S_L}{6}(z^2 - 1) + \frac{K_L}{24}(z^3 - 3z) - \frac{S_L^2}{36}(2z^3 - 5z)$$
Integrating $g(Z)$ analytically over $Z \ge z_\alpha$ using Hermite polynomial identities ($\int_a^\infty H_k(z)\phi(z)\,dz = H_{k-1}(a)\phi(a)$) gives the closed-form Boudt–Peterson–Croux (2008) Modified Expected Shortfall factor:
$$h(z_\alpha; S_L, K_L) = \frac{\phi(z_\alpha)}{1-\alpha}\left[1 + \frac{S_L}{6}z_\alpha + \frac{K_L}{24}(z_\alpha^2 - 1) - \frac{S_L^2}{36}(2z_\alpha^2 - 1)\right]$$
Then:
$$\text{VaR}_\alpha^{\text{CF}} = \hat{\mu}_L + \hat{\sigma}\,g(z_\alpha; S_{\text{eff}}, K_{\text{eff}}), \qquad \text{CVaR}_\alpha^{\text{CF}} = \hat{\mu}_L + \hat{\sigma}\,h(z_\alpha; S_{\text{eff}}, K_{\text{eff}})$$

**Monotonicity-Domain Projection (Maillard 2018 safeguard):**
The 4th-order polynomial $g(z)$ can lose monotonicity in the extreme tail when its leading cubic coefficient $c_3 = \frac{3K_L - 4S_L^2}{72} < 0$ or when $g'(z) < 0$ on $[z_{\min}, \infty)$ where $z_{\min} = \min_\alpha z_\alpha$.
1. When $c_3 \ge 0$, $\min_{z \ge z_{\min}} g'(z) \ge 0$, and $h(z_\alpha) \ge g(z_\alpha)$ for all $\alpha$, exact moments $(S_{\text{eff}}, K_{\text{eff}}) = (S_L, K_L)$ are used unchanged (`cf_domain_clamped = False`).
2. Otherwise (`cf_domain_clamped = True`), we project $(S_L, K_L)$ to the nearest tail-monotone domain: set $K_{\text{eff}} = \max(K_L, 0.0)$, cap $|S_{\text{eff}}| \le \sqrt{\frac{3}{4}K_{\text{eff}}}$, and if needed scale $(S_{\text{eff}}, K_{\text{eff}})$ radially by the largest $\gamma \in [0, 1]$ ensuring $g'(z) \ge 0$ on $[z_{\min}, \infty)$ and $h(z_\alpha) \ge g(z_\alpha)$ for all $\alpha$. This guarantees exact monotonicity and $\text{VaR}_\alpha^{\text{CF}} \le \text{CVaR}_\alpha^{\text{CF}}$ across all finite inputs.

### 2.5 Filtered Historical Simulation (FHS-EWMA) VaR & CVaR
Following Barone-Adesi, Giannopoulos & Vosper (1999) with strictly causal, unbiased Welford-EWMA variance ($\lambda = 0.94$ default):

1. **Causal state recursion ($t = 0, \dots, T-1$):**
   - At $t = 0$: $\bar{r}_0 = r_0$, $v_0 = 0$, $W_0 = 0$.
   - For $t \ge 1$:
     $$\delta_t = r_t - \bar{r}_{t-1}, \qquad \bar{r}_t = \bar{r}_{t-1} + \frac{\delta_t}{t+1}, \qquad \delta_{2,t} = r_t - \bar{r}_t, \qquad q_t = \delta_t \delta_{2,t} \ge 0$$
     $$W_t = \lambda W_{t-1} + 1, \qquad v_t = \frac{\lambda W_{t-1} v_{t-1} + q_t}{W_t}$$
     Note that $\mathbb{E}[q_t] = \sigma^2$ exactly for all $t \ge 1$, $v_t = 0$ identically for constant series, and $v_t$ depends solely on $r_{0..t}$.
   - Volatility series: $\sigma_t = \sqrt{v_t}$, with 1-step-ahead forecast $\hat{\sigma}_{T|T-1} = \sqrt{v_{T-1}}$ and mean forecast $\hat{\mu}_T = \bar{r}_{T-1}$.
2. **Causal standardized innovations:**
   For each $t \ge 2$ with $v_{t-1} > 10^{-24}$:
   $$z_t = \frac{r_t - \bar{r}_{t-1}}{\sqrt{\frac{t+1}{t}\,v_{t-1}}}$$
   When $|Z| \ge 15$, the first $\min(5, |Z| - 10)$ warm-up residuals are trimmed from the bootstrap pool to prevent early-recursion denominator noise. For very short series ($|Z| < 2$), the pool falls back to causal within-sample standardized residuals $(r - \bar{r}_{T-1}) / \hat{\sigma}$.
3. **Deterministic seeded bootstrap ($n_{\text{mc}} = 5000$, `seed = 42`):**
   Using `numpy.random.default_rng(seed)`, draw $n_{\text{mc}}$ indices uniformly with replacement from the residual pool and form simulated 1-step-ahead losses:
   $$r_T^{(b)} = \hat{\mu}_T + \hat{\sigma}_{T|T-1}\,z_{I_b}, \qquad L_T^{(b)} = -r_T^{(b)}, \quad b = 1, \dots, n_{\text{mc}}$$
   Compute $\text{VaR}_\alpha^{\text{FHS}}$ and $\text{CVaR}_\alpha^{\text{FHS}}$ on $\{L_T^{(b)}\}$ via the exact Section 2.2 empirical quantile and Acerbi–Tasche tail integral.

---

## 3. Historical Crypto Crisis Replay Scenarios (`CRISIS_SCENARIOS`)

Seven parameterized crisis shocks model severe crypto market, liquidity, stablecoin, counterparty, and ADL tail events:

| Scenario ID | Event | BTC Shock | ETH Shock | Alt $\beta$ | Corr$\to$1 Jump | Hourly Funding | Horizon (h) | Slippage Mult | Counterparty / Collateral Haircut | ADL Profit Haircut |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| `black_thursday_2020` | COVID liquidity crash (Mar 2020) | -45% | -50% | 1.35x | 0.96 | -0.25%/h | 24 | 10.0x | 0% | 0% |
| `may_2021_liquidation_crash` | China ban & leverage flush (May 2021) | -30% | -42% | 1.45x | 0.92 | -0.15%/h | 24 | 7.0x | 0% | 0% |
| `luna_ust_contagion_2022` | Terra/LUNA & 3AC contagion (May 2022) | -35% | -45% | 1.65x | 0.94 | -0.20%/h | 48 | 8.5x | 5% (contagion) | 0% |
| `ftx_venue_insolvency_2022` | FTX/Alameda insolvency (Nov 2022) | -25% | -32% | 1.50x | 0.90 | -0.18%/h | 48 | 8.0x | 80% on FTX (or largest venue) | 0% |
| `usdc_depeg_2023` | SVB / USDC depeg (Mar 2023) | -12% | -15% | 1.30x | 0.85 | -0.08%/h | 24 | 5.0x | 13% USDC collateral depeg | 0% |
| `yen_carry_shock_2024` | BoJ yen carry unwind (Aug 2024) | -18% | -25% | 1.40x | 0.91 | -0.10%/h | 24 | 6.0x | 0% | 0% |
| `hl_adl_cascade_2025` | Hyperliquid thin-book ADL cascade (2025) | -22% | -28% | 1.55x | 0.93 | -0.30%/h | 12 | 12.0x | 0% | 25% winning-leg ADL haircut |

### 3.1 Crisis Replay Accounting Model (`run_crisis_replay`)
For initial equity $E_0 > 0$, positions $\{i\}$ with signed notional $N_i$, asset beta $\beta_i$ (default `1.0`), and maintenance margin rate $\text{mmr}_i$ (`0.05` BTC/ETH, `0.10` alts, `0.0` stables; initial margin rate $\text{imr}_i = 2\,\text{mmr}_i$):
1. **Asset shock $s_i$:** `btc_shock` for BTC, `eth_shock` for ETH, `stablecoin_shock` for stables, and $\max(-0.95,\; \text{btc\_shock} \cdot \text{alt\_beta\_to\_btc} \cdot \beta_i)$ for alts.
2. **Mark-to-market price PnL:** $\text{PnL}_{\text{price}} = \sum_i N_i s_i$.
3. **Funding spike PnL:** $\text{PnL}_{\text{funding}} = \sum_{i \notin \text{stable}} (-N_i \cdot f_{\text{hourly}} \cdot H)$.
4. **Hedge basis dislocation loss:** On hedged notional $H_{\text{hedged}} = \min(\sum_{N_i>0} N_i, \sum_{N_i<0}|N_i|)$, $\text{Loss}_{\text{basis}} = H_{\text{hedged}} \cdot \text{corr\_to\_one\_jump} \cdot (\text{basis\_dislocation\_bp} \times 10^{-4})$.
5. **Venue counterparty & collateral haircut loss:**
   - Counterparty insolvency: if scenario `counterparty_haircut_pct > 0`, apply to explicitly matched `affected_venues` in `venue_allocations`; if none match (e.g. modern book tested against FTX insolvency), apply to the single largest venue by equity allocation (worst-case single-venue counterparty default).
   - Collateral depeg: `equity_usd * collateral_depeg_pct` (models USDC margin devaluation on `usdc_depeg_2023`).
   - Total $\text{Loss}_{\text{haircut}} = \text{Loss}_{\text{counterparty}} + \text{Loss}_{\text{depeg}}$.
6. **ADL haircut loss:** On profitable legs ($\text{PnL}_{\text{price}, i} > 0$), $\text{Loss}_{\text{adl}} = \sum_{i: \text{PnL}_{\text{price}, i} > 0} \text{adl\_haircut\_pct} \cdot \text{PnL}_{\text{price}, i}$.
7. **Pre-liquidation equity & post-shock margin:**
   $$E_{\text{pre}} = E_0 + \text{PnL}_{\text{price}} + \text{PnL}_{\text{funding}} - \text{Loss}_{\text{basis}} - \text{Loss}_{\text{haircut}} - \text{Loss}_{\text{adl}}$$
   $$G' = \sum_i |N_i|\max(0, 1 + s_i), \qquad \text{MM}' = \sum_i |N_i'|\,\text{mmr}_i, \qquad \text{IM}' = \sum_i |N_i'|\,\text{imr}_i$$
8. **Forced liquidation / margin-fit slippage:** Base one-way execution cost $c_0 = 10\text{ bp}$ (`0.0010`, consistent with `GROUND_TRUTH.md` §1.1: 4.5 bp HL taker + 2–6 bp slippage), stressed to $c_{\text{stress}} = c_0 \cdot \text{slippage\_multiplier}$:
   - If $G' > 0$ and $E_{\text{pre}} \le \text{MM}'$: full forced liquidation ($f_{\text{liq}} = 1.0$).
   - Else if $G' > 0$ and $\text{IM}' / E_{\text{pre}} > 0.80$ (APEX `MARGIN_MAX = 0.80`): partial margin-fit de-risking $f_{\text{liq}} = \min(1.0,\; 1.0 - 0.80\,E_{\text{pre}} / \text{IM}')$.
   - Else: $f_{\text{liq}} = 0.0$.
   - $\text{Cost}_{\text{forced\_liq}} = f_{\text{liq}} \cdot G' \cdot c_{\text{stress}}$.
9. **Post-shock equity, survival & liquidation distance:**
   $$E_{\text{after}} = E_{\text{pre}} - \text{Cost}_{\text{forced\_liq}}, \qquad \text{survived} = \mathbb{I}(E_{\text{after}} > \text{MM}' \;\wedge\; E_{\text{after}} > 0)$$
   $$\text{liquidation\_distance\_pct} = \begin{cases} 1.0 & \text{if } G' = 0 \text{ and } E_{\text{after}} > 0 \\ \max\left(0.0,\; \frac{E_{\text{after}} - \text{MM}'}{G'}\right) & \text{if } G' > 0 \\ 0.0 & \text{otherwise} \end{cases}$$
   Margin utilization after shock is $\text{IM}' / E_{\text{after}}$ capped at `100.0` when $E_{\text{after}} \le 0$ and $\text{IM}' > 0$ (strict JSON finiteness).

---

## 4. Cross-Venue Margin, Liquidation & ADL Stress Ladder

For each venue $v$ with collateral $C_v > 0$, positions $\{i \in v\}$, and market shock $s$ in `shock_grid`:
$$E_v(s) = C_v + \sum_{i \in v} N_i \cdot \max(-1.0,\; s\beta_i), \qquad \text{MM}_v(s) = \sum_{i \in v} |N_i|\max(0, 1 + s\beta_i)\,\text{mmr}_i$$
A venue breaches maintenance margin when $G_v(s) > 0$ and $E_v(s) \le \text{MM}_v(s)$.

### 4.1 Exact Analytical Liquidation Thresholds
Along any continuous ray where $1 + s\beta_i > 0$, solving $E_v(s^*) = \text{MM}_v(s^*)$ gives:
$$s^* = -\frac{C_v - \sum_{i \in v}|N_i|\text{mmr}_i}{\sum_{i \in v}\beta_i(N_i - |N_i|\text{mmr}_i)}$$
(refined by monotonic bisection on $[-1, 0]$ and $[0, 10]$ if any high-beta leg floors at zero price before liquidation).

### 4.2 Hyperliquid Verified ADL Risk Band (`apex/adl.py`, verified 2026-11-22)
For each profitable position ($\text{PnL}_i(s) > 0$) on a solvent venue ($E_v(s) > 0$):
$$\text{gain}_i(s) = \begin{cases} 1 + s_i & \text{if long } (N_i > 0) \\ \frac{1}{\max(1 + s_i, 10^{-6})} & \text{if short } (N_i < 0) \end{cases}, \qquad \text{ADL\_score}_i(s) = \text{gain}_i(s) \cdot \frac{|N_i'(s)|}{E_v(s)}$$
Venue ADL risk band follows `apex/adl.py`:
- `"HIGH"` if $\max_i \text{ADL\_score}_i(s) \ge 3.0$
- `"WATCH"` if $1.5 \le \max_i \text{ADL\_score}_i(s) < 3.0$
- `"LOW"` otherwise.

---

## 5. Ledoit-Wolf Shrinkage Covariance Estimator (`ledoit_wolf_cov`)

Given returns matrix $X \in \mathbb{R}^{T \times p}$ ($T \ge 2, p \ge 1$) with column-centered matrix $Y = X - \mathbf{1}\bar{x}^T$ and MLE sample covariance $S = \frac{1}{T}Y^T Y$:
1. **Isotropic target:** $\mu_{\text{tr}} = \text{tr}(S) / p$, $F = \mu_{\text{tr}} I_p$.
2. **Sample-to-target squared Frobenius distance:** $\delta^2 = \|S - F\|_F^2$.
3. **Asymptotic variance estimate (Ledoit & Wolf 2004, JMA):**
   $$\bar{\beta}^2 = \frac{1}{T^2}\sum_{t=1}^T \|y_t y_t^T - S\|_F^2 = \max\!\left(0,\; \frac{1}{T^2}\sum_{t=1}^T \|y_t\|_2^4 - \frac{1}{T}\|S\|_F^2\right)$$
4. **Optimal shrinkage intensity:** $\hat{\alpha} = \min(\bar{\beta}^2, \delta^2) / \delta^2 \in [0, 1]$ (with $\hat{\alpha} = 0$ if $\delta^2 \le 10^{-18}$).
5. **Estimator:**
   $$\hat{\Sigma}_{\text{LW}} = (1 - \hat{\alpha}) S + \hat{\alpha} F$$
   Exact symmetry is enforced via $\frac{1}{2}(\hat{\Sigma}_{\text{LW}} + \hat{\Sigma}_{\text{LW}}^T)$, with spectral floor $\lambda_k \ge 0$ to eliminate floating-point negative rounding on singular inputs. Guaranteed PSD for every $T \ge 2, p \ge 1$ (including $T < p$).

---

## 6. Hierarchical Risk Parity Allocator (`allocate_hrp`)

Following López de Prado (2016) on the Ledoit-Wolf covariance $\hat{\Sigma}_{\text{LW}}$ and implied correlation matrix $R$:
1. **Distance matrix:** $d_{ij} = \sqrt{\frac{1}{2}(1 - R_{ij})} \in [0, 1]$ with $d_{ii} = 0$.
2. **Tree clustering:** Single-linkage hierarchical clustering (`scipy.cluster.hierarchy.linkage(..., method="single")`).
3. **Quasi-diagonalization:** Exact dendrogram leaf seriation placing correlated assets adjacent.
4. **Recursive bisection:** Starting from $w = \mathbf{1}$, repeatedly split each cluster $C$ at $\lfloor |C|/2 \rfloor$ into $(C_1, C_2)$, evaluate each sub-cluster's inverse-variance portfolio variance $\tilde{V}_A = (w_A^{\text{IVP}})^T \Sigma_{A,A} w_A^{\text{IVP}}$, and rescale:
   $$\alpha = 1 - \frac{\tilde{V}_{C_1}}{\tilde{V}_{C_1} + \tilde{V}_{C_2}}, \qquad w[C_1] \leftarrow \alpha\,w[C_1], \qquad w[C_2] \leftarrow (1 - \alpha)\,w[C_2]$$
5. **Iterative cap projection (water-filling):** Target gross $G^* = \min(\text{target\_gross},\; \text{gross\_cap},\; p \cdot w_{\max})$ (default $\text{target\_gross} = 1.0$). Assets exceeding $w_{\max}$ are pinned to $w_{\max}$ and excess weight is redistributed proportionally across uncapped assets until $\max_i w_i \le w_{\max}$ and $\sum_i w_i = G^* \le \text{gross\_cap}$ (converges in $\le p$ steps).

---

## 7. Capped Fractional-Kelly Allocator with Turnover Cost (`allocate_fractional_kelly`)

### 7.1 Convex Optimization Formulation
For expected return vector $\mu \in \mathbb{R}^p$, symmetric PSD covariance $\Sigma \in \mathbb{R}^{p \times p}$, Kelly fraction $f_K > 0$ (default `0.25`), optional prior weights $w_{\text{prev}}$, and proportional one-way turnover cost $c = \text{turnover\_cost\_bp} \times 10^{-4}$ (applied when `prev_weights is not None`; $c = 0$ for fresh allocation when `prev_weights is None`):
$$\max_{w \in \mathbb{R}^p} \; \mu^T w - \frac{1}{2 f_K} w^T \Sigma w - c \|w - w_{\text{prev}}\|_1$$
subject to the closed convex constraint polytope $\mathcal{C}$:
- **Per-asset cap:** $|w_i| \le w_{\max}$ (default `0.05`, matching APEX mainnet pilot 5% per-coin cap in `GROUND_TRUTH.md` §4).
- **Gross cap:** $\sum_{i=1}^p |w_i| \le G_{\max}$ (default `2.0`, matching APEX mainnet pilot 2.0x gross cap).
- **Net exposure cap:** $\left|\sum_{i=1}^p w_i\right| \le N_{\max}$ (default `0.5`).
- **Venue concentration cap (optional):** $\sum_{i \in S_v} |w_i| \le G_v$ for each venue $v$ when `venue_map` and `max_venue_gross` are supplied.

When constraints are inactive and $c = 0$, the exact global optimum recovers classical fractional Kelly $w^* = f_K \Sigma^{-1} \mu$.

### 7.2 Deterministic ADMM + Dykstra Polytope Projection Solver
Split the objective into three exact blocks ($w = z$, $w = u$):
$$\min_{w, z, u} \; \frac{1}{2 f_K} w^T \Sigma w - \mu^T w + c \|z - w_{\text{prev}}\|_1 + \mathbb{I}_{\mathcal{C}}(u)$$
with scale-invariant penalty $\rho = \max\!\left(\text{tr}(\Sigma)/(p\,f_K),\; 0.25\max_i|\mu_i| / \max(\min(w_{\max}, G_{\max}), 10^{-3}),\; 10^{-6}\right)$:
1. **$w$-update (single pre-factored Cholesky solve):** $(\frac{1}{f_K}\Sigma + 2\rho I) w^{k+1} = \mu + \rho(z^k - y_1^k) + \rho(u^k - y_2^k)$.
2. **$z$-update (exact L1 proximal / no-trade deadband):** $z^{k+1} = w_{\text{prev}} + \mathcal{S}_{c/\rho}(w^{k+1} + y_1^k - w_{\text{prev}})$, where $\mathcal{S}_\tau(x) = \text{sign}(x)\max(|x| - \tau, 0)$.
3. **$u$-update (exact Euclidean projection onto $\mathcal{C}$):** Dykstra's alternating projection (with Birgin–Raydan 2005 primal + dual-increment convergence rule) across box $|u_i| \le w_{\max}$, L1 ball $\|u\|_1 \le G_{\max}$ (Duchi et al. 2008 exact simplex projection), net-exposure slab $|\mathbf{1}^T u| \le N_{\max}$, and optional disjoint venue L1 balls $\|u_{S_v}\|_1 \le G_v$.
4. **Dual updates:** $y_1^{k+1} = y_1^k + w^{k+1} - z^{k+1}$, $y_2^{k+1} = y_2^k + w^{k+1} - u^{k+1}$.
5. **Final hard feasibility projection:** Post-convergence Dykstra projection guarantees strict satisfaction of all box, gross, net, and venue limits to machine precision ($\le 10^{-12}$).

---

## 8. Acceptance & Verification Checks

All checks execute strictly offline in `tests/test_stress_engine.py`:
1. VaR $\le$ CVaR monotonicity at 95% and 99% across Historical, Normal, Cornish-Fisher, and FHS-EWMA; 95% $\le$ 99% monotonicity.
2. Cornish-Fisher fat-tail & negative-skew sensitivity ($\text{VaR}_{99}^{\text{CF}} > \text{VaR}_{99}^{\text{Norm}}$ on leptokurtic / crash-skewed series) and extreme-moment domain safety.
3. Deterministic seeded FHS-EWMA reproducibility (identical seed -> bit-for-bit identical output) and volatility-regime responsiveness.
4. Edge-case handling: short series ($T = 1, 2, 3$), constant / zero-variance series, NaN / Inf rejection.
5. All 7 crisis scenarios: exact schema, venue counterparty haircut on `ftx_venue_insolvency_2022`, USDC collateral depeg on `usdc_depeg_2023`, ADL haircut on `hl_adl_cascade_2025`, and liquidation breach (`survived == False`) on over-levered books vs survival on conservative books.
6. Cross-venue liquidation ladder: exact analytical vs grid liquidation thresholds, downside & upside (net-short) breaches, and verified Hyperliquid ADL risk bands (`LOW`, `WATCH`, `HIGH`).
7. Ledoit-Wolf PSD eigenvalues (including rank-deficient $T < p$ matrices) and exact shrinkage bounds $\hat{\alpha} \in [0, 1]$.
8. HRP weight sum, cluster-level diversification vs IVP, and strict `max_weight` & `gross_cap` enforcement.
9. Fractional-Kelly hard cap enforcement (gross, net, per-asset, venue concentration), exact agreement with $f_K \Sigma^{-1}\mu$ when unconstrained, and monotone turnover drag reduction as `turnover_cost_bp` increases.
10. Strict causal integrity: perturbing future returns at $s > t$ leaves `ewma_volatility` and `rolling_var_cvar` at indices $\le t$ bit-for-bit unchanged.
11. Zero-NaN strict JSON serialization (`json.dumps(..., allow_nan=False)`) across every public API and `portfolio_risk_dashboard`.
