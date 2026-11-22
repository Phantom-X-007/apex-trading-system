# DRAFT Pre-Registration & Mathematical Specification: Institutional Options Volatility Surface (Arbitrage-Free SVI), Full 1st/2nd-Order Greeks & Crypto Tail-Hedging Engine (`options_vol_surface`)

> **Status:** Draft mathematical specification and offline causal engine in `docs/pending/`. **Not yet registered in `docs/HL_EDGE.md`; firm trial count unchanged.** Pure offline math engine (`stdlib + numpy + scipy` only): zero network calls, zero disk I/O, zero signing or exchange credentials, zero live order paths. Per `docs/GROUND_TRUTH.md` §5, this draft must be reviewed and merged by the main agent before running any historical or forward research trials, and passing offline tests does **not** authorize live capital or options execution.

---

## 1. Scope, Units, Sign Conventions, and Clock Domains

This specification defines a strictly causal, deterministic, offline institutional crypto options engine (`apex/strategies/options_vol_surface.py`) covering five tightly coupled components:

1. **Gatheral (2004) Raw SVI Volatility Surface Calibration & Static No-Arbitrage Verification** (Gatheral & Jacquier 2014 butterfly density $g(k) \ge 0$, Roger Lee 2004 asymptotic wing slope bound, and calendar-spread total-variance monotonicity).
2. **Exact Analytical Black-Scholes / Black-76 Pricing & Complete 1st/2nd-Order Greeks** (`price`, `delta`, `gamma`, `vega`, `theta`, `vanna`, `volga`, `charm`) for both **Linear USDC-Margined** contracts and **Deribit Inverse Coin-Margined** contracts (verifying $\Delta_{\text{coin}} = \Delta_{\text{BS}} - V_{\text{coin}}$ and inverse PnL convexity).
3. **Surface Dislocation Metrics** (`ATM IV` term structure via variance-linear interpolation, exact 25-delta Risk Reversal `RR25`, 25-delta Butterfly `BF25`, ATM skew slope & smile curvature, term-structure slope `IV_90d - IV_7d`, and static arbitrage violation diagnostics).
4. **Carry-Book Crash-Tail Hedge Optimizer** (deterministic Rockafellar-Uryasev Left-Tail CVaR LP sizing multi-wing OTM crash puts under `-30% / -40% / -50%` crash scenarios within a strict annual premium/theta budget and Deribit-realistic execution friction).
5. **Strictly Causal Surface Dislocation Signal Generator** (zero lookahead; passes mandatory `GROUND_TRUTH.md §6.5` future-perturbation invariance and shuffled-label controls).

### 1.1 Units, Calendar, and Sign Conventions

| Quantity | Unit | Convention |
|---|---|---|
| Time to expiry (`tte_years`, $T$) | Years | 24/7 crypto calendar: $T = \text{tte\_days} / 365.0$ (`GROUND_TRUTH.md` §1.2, §5). |
| Spot ($S$), Forward ($F$), Strike ($K$) | USD per coin | Strictly positive finite floats ($S, F, K > 0$). |
| Log-moneyness ($k$) | Dimensionless | $k = \ln(K / F)$. OTM puts have $k < 0$; OTM calls have $k > 0$; ATM forward is $k = 0$. |
| Implied volatility ($\sigma$, `iv`) | $\text{yr}^{-1/2}$ | Annualized decimal (e.g., `0.65` = 65% vol). $1\text{ bp}$ of IV $= 10^{-4}$ (0.01 vol points). |
| Total implied variance ($w$) | Dimensionless | $w(k, T) = \sigma^2(k, T) \cdot T$. |
| Risk-free / carry rate ($r$) | $\text{yr}^{-1}$ | Continuously compounded annualized rate (default `0.0`, where Black-Scholes and Black-76 are identical). |
| Vega ($\mathcal{V}$) | Price per $1.00$ vol | Exact $\partial V / \partial \sigma$ (100 vol points); divide by `100.0` for per-1-vol-point sensitivity. |
| Theta ($\Theta$) | Price per year | Exact $\partial V / \partial t = -\partial V / \partial T$ (negative for long options at $r = 0$); divide by `365.0` for daily theta. |
| Charm | Delta per year | Exact $\partial \Delta / \partial t = -\partial \Delta / \partial T = \partial \Theta / \partial S$. |
| Portfolio gross (`portfolio_gross`, $G$) | Dimensionless | $\sum |\text{notional}| / \text{equity}$ (e.g., `2.0` = 2.0x gross, matching `GROUND_TRUTH.md` §4 & `apex/desk/risk.py:16`). |
| Timestamps | Naive UTC / epoch ms | `event_ms` (venue quote timestamp) and `recv_ms` (local arrival timestamp) are kept separate and never mixed (`GROUND_TRUTH.md` §0.2, §6.1). Quotes with `recv_ms - event_ms > max_quote_age_ms` are rejected as stale. |

---

## 2. Gatheral (2004) Raw SVI Parameterization & Static No-Arbitrage

### 2.1 Raw SVI Formula and Derivatives

For a fixed expiry slice $T > 0$ with forward $F > 0$, define log-moneyness $k = \ln(K / F)$ and Raw SVI parameter tuple $\chi = (a, b, \rho, m, \sigma)$ with domain $a \in \mathbb{R}$, $b \ge 0$, $\rho \in (-1, 1)$, $m \in \mathbb{R}$, $\sigma > 0$. Let $\Delta = k - m$ and $R = \sqrt{\Delta^2 + \sigma^2}$.

The total implied variance $w(k; \chi) = \sigma_{\text{BS}}^2(k, T) \cdot T$ and its exact first and second derivatives with respect to $k$ are:

$$w(k) = a + b \left(\rho \Delta + R\right)$$

$$w'(k) = b \left(\rho + \frac{\Delta}{R}\right)$$

$$w''(k) = \frac{b \sigma^2}{R^3}$$

The analytical global minimum of $w(k)$ over $k \in \mathbb{R}$ occurs at $\Delta^* = -\frac{\rho \sigma}{\sqrt{1 - \rho^2}}$ and equals:

$$w_{\min} = \min_{k \in \mathbb{R}} w(k) = a + b \sigma \sqrt{1 - \rho^2}$$

Positivity of implied volatility everywhere requires $w_{\min} > 0$.

### 2.2 Gatheral-Jacquier (2014) Butterfly No-Arbitrage Condition

By Breeden-Litzenberger, the risk-neutral terminal density $p(K) = e^{r T} \frac{\partial^2 C}{\partial K^2}$ is non-negative if and only if the Gatheral-Jacquier butterfly density function $g(k)$ is non-negative:

$$p(K) = \frac{e^{-k} \phi(d_-(k))}{F \sqrt{w(k)}} g(k) \ge 0 \iff g(k) \ge 0$$

where $d_-(k) = -\frac{k}{\sqrt{w(k)}} - \frac{\sqrt{w(k)}}{2}$ and:

$$g(k) = \left(1 - \frac{k w'(k)}{2 w(k)}\right)^2 - \frac{\left(w'(k)\right)^2}{4}\left(\frac{1}{w(k)} + \frac{1}{4}\right) + \frac{w''(k)}{2}$$

**Asymptotic Roger Lee (2004) Wing-Slope Bound:** As $k \to \pm \infty$, $w''(k) \to 0$ and $1 - \frac{k w'(k)}{2 w(k)} \to \frac{1}{2}$, so:

$$\lim_{k \to +\infty} g(k) = \frac{4 - b^2(1 + \rho)^2}{16}, \qquad \lim_{k \to -\infty} g(k) = \frac{4 - b^2(1 - \rho)^2}{16}$$

Therefore, global butterfly no-arbitrage requires:
1. $w(k) > 0$ on the verification grid (and $w_{\min} > 0$),
2. $g(k) \ge -\varepsilon_{\text{tol}}$ for all $k \in \mathcal{K}_{\text{grid}}$, and
3. Roger Lee's asymptotic wing slope bound: $b (1 + |\rho|) \le 2$.

### 2.3 Calendar-Spread No-Arbitrage Condition

For zero-dividend underlying assets (crypto spot/futures) expressed in forward log-moneyness $k = \ln(K / F_T)$, Gatheral & Jacquier (2014, Lemma 2.1) establishes that a volatility surface is free of calendar-spread arbitrage between expiries $0 < T_1 < T_2$ if and only if total implied variance is non-decreasing in maturity at every fixed $k$:

$$w(k, T_2) - w(k, T_1) \ge -\varepsilon_{\text{tol}} \qquad \forall k \in \mathcal{K}_{\text{grid}}$$

Additionally, asymptotic wing non-crossing over all $k \in \mathbb{R}$ is diagnosed via:

$$b_2(1 + \rho_2) \ge b_1(1 + \rho_1) \quad \text{and} \quad b_2(1 - \rho_2) \ge b_1(1 - \rho_1)$$

### 2.4 Deterministic Two-Stage SVI Calibration (`calibrate_svi_slice`)

To avoid local-minimum traps and ensure bit-for-bit determinism (zero RNG):

1. **Stage 0 — Zeliade (2009) Quasi-Explicit Global Seeding:** Writing $w(k) = a + c R + d \Delta$ with $c = b \ge 0$ and $d = b \rho$, $w(k)$ is strictly linear in $(a, c, d)$ for any fixed $(m, \sigma)$. A deterministic 2D grid over $(m, \sigma)$ solves weighted $N \times 3$ linear least squares, projects onto the feasible Lee-bounded cone ($b \in [0, 2/(1+|\rho|)]$, $|\rho| < 1$, $w_{\min} > 0$), and ranks candidate starting points by weighted IV RMSE.
2. **Stage 1 — Bounded Trust-Region Reflective (`scipy.optimize.least_squares(..., method="trf")`) with Exact Analytical Jacobian:** From the top distinct grid seeds plus an ATM-centered seed, minimize weighted IV residuals $r_i(\chi) = \sqrt{\omega_i} \left(\sqrt{\max(w(k_i; \chi), 10^{-12}) / T} - \sigma_i^{\text{mkt}}\right)$ using exact analytical partials $\partial \hat{\sigma}_i / \partial (a, b, \rho, m, \sigma)$.
3. **Stage 2 — Arbitrage-Free Projection (Conditional):** If Stage 1's best fit triggers any butterfly or Lee-bound violation on a dense extended verification grid $\mathcal{K}_{\text{check}} \supseteq [\min(-1.5, k_{\min}-0.5), \max(1.5, k_{\max}+0.5)]$, augment residuals with smooth hinge penalties on $\max(0, \epsilon_g - g(k_{\text{check}}))$, $\max(0, \epsilon_w - w_{\min})$, and $\max(0, b(1+|\rho|) - 1.999)$ and re-solve deterministically. The returned `butterfly_no_arb` flag always reflects the unmanipulated output of `check_butterfly_no_arb`.

---

## 3. Exact Analytical Black-Scholes / Black-76 Pricing, 1st & 2nd-Order Greeks, and Deribit Inverse Conversion

### 3.1 Linear USDC-Margined Options (`inverse_coin_margined = False`)

For spot $S > 0$, strike $K > 0$, time to expiry $T > 0$, implied vol $\sigma > 0$, rate $r \in \mathbb{R}$, let $D = e^{-r T}$, $v = \sigma \sqrt{T}$, and:

$$d_1 = \frac{\ln(S / K) + (r + \frac{1}{2}\sigma^2) T}{\sigma \sqrt{T}}, \qquad d_2 = d_1 - \sigma \sqrt{T}$$

*(When $r = 0$, $F = S$ and Black-Scholes is algebraically identical to Black-76. For general $r$ with zero dividend yield, $F = S e^{r T}$ and $C = e^{-r T}[F N(d_1) - K N(d_2)] = S N(d_1) - K D N(d_2)$.)*

Using the standard normal PDF $\phi(x) = \frac{1}{\sqrt{2\pi}} e^{-x^2/2}$, CDF $N(x)$, and the identity $S \phi(d_1) = K D \phi(d_2)$:

| Quantity | Call ($\text{is\_call} = \text{True}$) | Put ($\text{is\_call} = \text{False}$) | Derivative Identity |
|---|---|---|---|
| Price $V_{\text{USD}}$ | $S N(d_1) - K D N(d_2)$ | $K D N(-d_2) - S N(-d_1)$ | Put-Call Parity: $V_C - V_P = S - K D$ |
| Delta $\Delta_{\text{BS}}$ | $N(d_1)$ | $N(d_1) - 1 = -N(-d_1)$ | $\partial V_{\text{USD}} / \partial S$ |
| Gamma $\Gamma_{\text{BS}}$ | $\dfrac{\phi(d_1)}{S \sigma \sqrt{T}}$ | $\dfrac{\phi(d_1)}{S \sigma \sqrt{T}}$ | $\partial^2 V_{\text{USD}} / \partial S^2 = \partial \Delta_{\text{BS}} / \partial S$ |
| Vega $\mathcal{V}_{\text{BS}}$ | $S \phi(d_1) \sqrt{T}$ | $S \phi(d_1) \sqrt{T}$ | $\partial V_{\text{USD}} / \partial \sigma$ |
| Theta $\Theta_{\text{BS}}$ | $-\dfrac{S \phi(d_1) \sigma}{2\sqrt{T}} - r K D N(d_2)$ | $-\dfrac{S \phi(d_1) \sigma}{2\sqrt{T}} + r K D N(-d_2)$ | $\partial V_{\text{USD}} / \partial t = -\partial V_{\text{USD}} / \partial T$ |
| Vanna $\text{Vanna}_{\text{BS}}$ | $-\phi(d_1) \dfrac{d_2}{\sigma}$ | $-\phi(d_1) \dfrac{d_2}{\sigma}$ | $\partial^2 V_{\text{USD}} / (\partial S \partial \sigma) = \partial \Delta_{\text{BS}} / \partial \sigma$ |
| Volga $\text{Volga}_{\text{BS}}$ | $S \phi(d_1) \sqrt{T} \dfrac{d_1 d_2}{\sigma}$ | $S \phi(d_1) \sqrt{T} \dfrac{d_1 d_2}{\sigma}$ | $\partial^2 V_{\text{USD}} / \partial \sigma^2 = \partial \mathcal{V}_{\text{BS}} / \partial \sigma$ |
| Charm $\text{Charm}_{\text{BS}}$ | $-\phi(d_1) \dfrac{2 r T - d_2 \sigma \sqrt{T}}{2 T \sigma \sqrt{T}}$ | $-\phi(d_1) \dfrac{2 r T - d_2 \sigma \sqrt{T}}{2 T \sigma \sqrt{T}}$ | $-\partial \Delta_{\text{BS}} / \partial T = \partial \Theta_{\text{BS}} / \partial S$ |

### 3.2 Deribit Inverse Coin-Margined Options (`inverse_coin_margined = True`)

On Deribit, BTC and ETH options are quoted, margined, and settled in the underlying coin (1 contract = 1 coin). The coin-denominated option value is:

$$V_{\text{coin}}(S, T, \sigma) = \frac{V_{\text{USD}}(S, T, \sigma)}{S}$$

Differentiating with respect to spot $S$:

$$\frac{\partial V_{\text{coin}}}{\partial S} = \frac{1}{S}\frac{\partial V_{\text{USD}}}{\partial S} - \frac{V_{\text{USD}}}{S^2} = \frac{\Delta_{\text{BS}} - V_{\text{coin}}}{S}$$

Because 1 coin notional ($S$ USD contracts) of a Deribit inverse perpetual/future earns coin PnL $d\text{PnL}_{\text{fut,coin}} = \frac{dS}{S}$ for an infinitesimal move $dS$, the exact **coin-margined hedge delta** (net BTC delta after paying $V_{\text{coin}}$ BTC premium out of coin collateral) is:

$$\Delta_{\text{coin}} = S \frac{\partial V_{\text{coin}}}{\partial S} = \Delta_{\text{BS}} - V_{\text{coin}}$$

Equivalently, in closed form (using $S \phi(d_1) = K D \phi(d_2)$):

$$\Delta_{\text{coin}, C} = \frac{K D}{S} N(d_2), \qquad \Delta_{\text{coin}, P} = -\frac{K D}{S} N(-d_2)$$

**Inverse PnL Convexity & Complete Self-Consistent Coin-Margined Greeks:**

| Metric | Inverse Coin-Margined Formula | Exact Derivative Identity |
|---|---|---|
| Price (`price`) | $V_{\text{coin}} = V_{\text{USD}} / S$ | Coin premium per 1-coin contract |
| Delta (`delta`) | $\Delta_{\text{coin}} = \Delta_{\text{BS}} - V_{\text{coin}}$ | $S \cdot \partial V_{\text{coin}} / \partial S$ |
| Gamma (`gamma`) | $\Gamma_{\text{coin}} = \Gamma_{\text{BS}} - \dfrac{\Delta_{\text{coin}}}{S}$ | $\partial \Delta_{\text{coin}} / \partial S$ |
| Vega (`vega`) | $\mathcal{V}_{\text{coin}} = \mathcal{V}_{\text{BS}} / S = \phi(d_1)\sqrt{T}$ | $\partial V_{\text{coin}} / \partial \sigma$ |
| Theta (`theta`) | $\Theta_{\text{coin}} = \Theta_{\text{BS}} / S$ | $-\partial V_{\text{coin}} / \partial T$ |
| Vanna (`vanna`) | $\text{Vanna}_{\text{coin}} = \text{Vanna}_{\text{BS}} - \mathcal{V}_{\text{coin}} = -\phi(d_1)\dfrac{d_1}{\sigma}$ | $\partial \Delta_{\text{coin}} / \partial \sigma = S \cdot \partial \mathcal{V}_{\text{coin}} / \partial S$ |
| Volga (`volga`) | $\text{Volga}_{\text{coin}} = \text{Volga}_{\text{BS}} / S$ | $\partial \mathcal{V}_{\text{coin}} / \partial \sigma$ |
| Charm (`charm`) | $\text{Charm}_{\text{coin}} = \text{Charm}_{\text{BS}} - \Theta_{\text{coin}}$ | $-\partial \Delta_{\text{coin}} / \partial T = S \cdot \partial \Theta_{\text{coin}} / \partial S$ |

**Key Convexity Property:** For an inverse put, $\Delta_{\text{coin}, P} < 0$, so $-\Delta_{\text{coin}, P}/S > 0$ and $\Gamma_{\text{coin}, P} = \Gamma_{\text{BS}} + \frac{K D}{S^2} N(-d_2) > \Gamma_{\text{BS}}$ strictly! In a crash ($S \downarrow$), coin-denominated put payoff $\max(K/S - 1, 0)$ accelerates hyperbolically in $1/S$ (extra positive coin-gamma), whereas deep ITM inverse calls have $\Delta_{\text{coin}, C} \to 0$ (concave/negative coin-gamma once $K/S \ll 1$).

---

## 4. Volatility Surface Dislocation Metrics (`extract_surface_metrics`)

Given calibrated or parameter-specified slices $\{(T_j, \chi_j)\}_{j=1}^M$ sorted by $0 < T_1 < \dots < T_M$:

1. **ATM Implied Volatility:** $\sigma_{\text{ATM}}(T_j) = \sqrt{w(0, T_j) / T_j}$.
2. **Total-Variance Term Interpolation:** For reference tenors $T^* \in \{7/365, 30/365, 90/365\}$, total variance $w(0, T^*)$ is linearly interpolated in $T$ between bracketing slices (clamped at endpoints) and converted to $\text{IV}(T^*) = \sqrt{w(0, T^*)/T^*}$. Linear interpolation in total variance preserves calendar-spread monotonicity.
3. **Exact 25-Delta Strikes on the SVI Smile:** Solve forward Black-76 delta equations deterministically via safeguarded Brent root-finding (`scipy.optimize.brentq`) on $d_1(k) = -k/\sqrt{w(k)} + \frac{1}{2}\sqrt{w(k)}$:
   - 25-delta Call log-moneyness $k_{25C}$: $d_1(k_{25C}) = N^{-1}(0.25) \approx -0.67449$.
   - 25-delta Put log-moneyness $k_{25P}$: $d_1(k_{25P}) = N^{-1}(0.75) \approx +0.67449$.
4. **25-Delta Risk Reversal (`RR25`):**
   $$\text{RR}_{25}(T) = \sigma(k_{25C}, T) - \sigma(k_{25P}, T)$$
   Negative $\text{RR}_{25}$ indicates put skew (crash-fear premium); positive indicates upside call skew.
5. **25-Delta Butterfly (`BF25`):**
   $$\text{BF}_{25}(T) = \frac{\sigma(k_{25C}, T) + \sigma(k_{25P}, T)}{2} - \sigma_{\text{ATM}}(T)$$
   Measures wing richness / tail convexity relative to ATM.
6. **ATM Skew Slope & Smile Curvature:** Exact analytical derivatives of $\sigma(k) = \sqrt{w(k)/T}$ at $k = 0$:
   $$\sigma'(0) = \frac{w'(0)}{2 T \sigma_{\text{ATM}}}, \qquad \sigma''(0) = \frac{2 w(0) w''(0) - (w'(0))^2}{4 T^{1/2} (w(0))^{3/2}}$$
7. **Term-Structure Slope:**
   $$\text{TermSlope}_{90\text{d}-7\text{d}} = \text{IV}_{90\text{d}} - \text{IV}_{7\text{d}}$$
   Positive = contango (calm); negative = backwardation (front-end panic).
8. **Static Arbitrage Audit:** Runs `check_butterfly_no_arb` on every slice $j$ and `check_calendar_no_arb` on every consecutive maturity pair $(T_j, T_{j+1})$, returning explicit violation records and `has_static_arbitrage` / `is_arbitrage_free` flags.

---

## 5. Carry-Book Crash-Tail Hedge Optimizer (`design_crash_tail_hedge`)

### 5.1 Execution Friction Model (Deribit-Realistic, No Mid Fills)

Per `docs/GROUND_TRUTH.md` §6.2 and `apex/strategies/vol_tail_overlay.py`, options are never filled at mid. Note per `GROUND_TRUTH.md` §1.2 that Deribit's options fee schedule is marked **UNVERIFIED** for live execution and must be re-confirmed before any live test; here we apply the conservative published base-tier convention:

- One-way option fee per 1-coin contract: $f_{\text{opt}}(S, V) = \min(3.0 \times 10^{-4} \cdot S,\; 0.125 \cdot V)$.
- One-way bid-ask half-spread on OTM puts: $h_{\text{spread}}(V) = 0.04 \cdot V$ (4% of option premium per side).
- Minimum quotable option price tick filter: $V \ge 10^{-4} \cdot S$ (1 bp of spot, matching Deribit's 0.0001 BTC tick) and $|\Delta_{\text{put}}| \ge 0.005$ so the optimizer can never exploit unquotable floating-point dust.
- All-in entry cost per contract: $c_j = V_{\text{put}}(K_j) + f_{\text{opt}}(S, V_{\text{put}}(K_j)) + h_{\text{spread}}(V_{\text{put}}(K_j))$.
- Conservative exit/settlement cost on crash monetization: $e_{s,j} = \min(3.0 \times 10^{-4} \cdot S_s,\; 0.125 \cdot \max(K_j - S_s, 0))$.

### 5.2 Carry / MM Book Left-Tail Loss & Rockafellar-Uryasev CVaR Linear Program

For portfolio equity $E > 0$, gross multiple $G > 0$, horizon $T = \text{tte\_days}/365$, and annual premium budget rate $\beta_{\max} = \text{max\_annual\_premium\_pct}$ (default `1.5%`):

- Per-roll cash outlay cap:
  $$B_{\text{period}} = \beta_{\max} \cdot E \cdot T$$
- Smile IV at candidate strike $K_j$:
  $$\sigma(K_j) = \operatorname{clip}\!\left(\sigma_{\text{ATM}} + \text{skew\_slope} \cdot \ln(K_j / S),\; 0.05,\; 5.0\right)$$
- Crash scenario set $s \in \{-30\%, -40\%, -50\%\}$ with shocked spots $S_s = S(1 - d_s)$ and conditional crash weights $p_s = (0.40, 0.35, 0.25)$:
  - Unhedged carry/MM book loss (modeling residual crash beta plus convex basis/liquidation gap loss scaling with gross leverage $G$):
    $$L_s^{\text{unhedged}} = \min\!\left(E,\; E \cdot G \cdot \left(0.12\, d_s + 0.35\, d_s^2\right)\right)$$
  - Conservative intrinsic net payoff per contract in scenario $s$:
    $$a_{s,j} = \max(K_j - S_s, 0) - e_{s,j}$$
  - Hedged portfolio loss in scenario $s$:
    $$L_s(n) = L_s^{\text{unhedged}} + \sum_{j=1}^M c_j n_j - \sum_{j=1}^M a_{s,j} n_j$$

We solve the exact **Rockafellar-Uryasev (2000) Left-Tail CVaR Linear Program** via `scipy.optimize.linprog(..., method="highs")`:

$$\min_{n \ge 0,\; \zeta \in \mathbb{R},\; u \ge 0} \quad 0.45 \sum_{s} p_s L_s(n) + 0.55 \left(\zeta + \frac{1}{1 - \alpha_{\text{tail}}} \sum_{s} p_s u_s\right)$$

subject to:
1. $u_s \ge L_s(n) - \zeta \quad \forall s$ (CVaR epigraph at tail level $\alpha_{\text{tail}} = 0.50$),
2. $\sum_{j=1}^M c_j n_j \le B_{\text{period}}$ (strict annualized premium/theta budget: $\frac{\sum c_j n_j}{T \cdot E} \le \beta_{\max}$),
3. $c_j n_j \le 0.65\, B_{\text{period}} \quad \forall j$ (per-strike budget concentration cap when $\ge 2$ liquid strikes exist, eliminating single-strike pin risk),
4. $\sum_{j:\, K_j > 0.70 S} c_j n_j \ge 0.35 \sum_{j=1}^M c_j n_j$ (two-zone crash ladder floor whenever liquid strikes exist in both the moderate-crash zone $K > 0.70 S$ and deep-crash zone $K \le 0.70 S$, guaranteeing intrinsic `-30%` coverage alongside `-40%` / `-50%` deep-tail convexity),
5. $\sum_{j=1}^M n_j S \le G \cdot E$ (notional cap preventing leverage explosion in low-vol regimes).

Because `linprog(method="highs")` is deterministic and convex, the solution is globally optimal and bit-for-bit reproducible.

---

## 6. Strictly Causal Vol-Surface Dislocation Signals (`generate_vol_surface_signals_causal`)

For a chronologically non-decreasing sequence of surface snapshots $\{H_0, H_1, \dots, H_{N-1}\}$:

1. At index $t$, extract metrics solely from $H_t$ via `extract_surface_metrics`.
2. Check clock freshness (`recv_ms - event_ms <= max_quote_age_ms` when both timestamps are supplied) and static arbitrage (`has_static_arbitrage`). Stale snapshots emit `regime = "STALE"`, `is_valid = False`, and zero signals; surfaces with static arbitrage emit `static_arb_alert = True` and suppress directional vol trading signals (`0.0`).
3. Compute trailing z-scores (`rr25_z`, `bf25_z`, `term_slope_z`, `atm_iv_z`) strictly from the prior causal rolling window $H_{\max(0, t - L)}, \dots, H_{t-1}$ (requiring at least `min_history` valid prior observations; zero during warmup). No future slice $H_{s}$ ($s > t$) is ever read, normalized against, or allowed to alter state at $\le t$.
4. Emit bounded regime and dislocation outputs:
   - `regime` $\in \{\text{"CALM\_CONTANGO"}, \text{"NEUTRAL"}, \text{"STRESS\_SKEW"}, \text{"CRISIS\_BACKWARDATION"}, \text{"ARB\_ALERT"}, \text{"STALE"}\}$.
   - `carry_risk_scale` $\in [0.25, 1.0]$ (throttles carry leverage when front-end IV inverts into backwardation).
   - `vol_carry_signal` $\in [0.0, 1.0]$ (strictly `0.0` in backwardation or stress — never short gamma in a crash).
   - `tail_hedge_budget_mult` $\in [0.5, 1.5]$ (scales up cheap wing accumulation when `bf25_z < 0` in calm contango).
   - `composite_dislocation_score` $\in [-1.0, 1.0]$.

---

## 7. Research Controls, Verification Bars, and Non-Authorization

- **Mandatory Lookahead Shuffling Test (`GROUND_TRUTH.md` §6.5):**
  1. Perturbing or permuting all surface slices for $t > t_0$ must leave every signal output for $t \le t_0$ bit-for-bit identical.
  2. Shuffling future returns against causal dislocation signals must yield near-zero mean information coefficient (null control).
- **Offline Verification Suite (`tests/test_options_vol_surface.py`):**
  1. Exact Raw SVI parameter recovery on synthetic market smiles (`RMSE < 1e-4`).
  2. Butterfly (`g(k) < 0`, Lee wing slope $> 2$, negative total variance) and calendar (`w(k, T2) < w(k, T1)`) arbitrage detection.
  3. Put-call parity and central finite-difference verification of ALL 7 analytical Greeks (`delta`, `gamma`, `vega`, `theta`, `vanna`, `volga`, `charm`) across calls/puts, zero/non-zero rates, and linear vs. Deribit inverse coin-margined contracts.
  4. Deribit inverse coin-delta identity (`coin_delta == bs_delta - coin_price`) and strict inverse put coin-gamma convexity (`gamma_coin_put > gamma_bs_put`).
  5. Crash-tail hedge optimizer strictly improves `-30%`, `-40%`, and `-50%` crash equity while respecting `max_annual_premium_pct`.
  6. Strict JSON-safety (`json.dumps(..., allow_nan=False)`) and AST purity audit (zero I/O, zero network, zero RNG).
- **Future Historical Study Registration (not run here):** Any future backtest on Deribit historical options surfaces must first be registered in `docs/HL_EDGE.md` with explicit dev/holdout split, double-cost stress, one-day-late degradation check, and `PORTFOLIO_GATES` (`GROUND_TRUTH.md` §5).
