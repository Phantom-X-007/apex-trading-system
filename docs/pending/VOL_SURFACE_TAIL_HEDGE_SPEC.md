# Wave 12 Mathematical Specification & Pre-Registration Draft: SVI Volatility Surface, 25-Delta Skew Arbitrage & Funding-Financed Tail-Crash Insurance (`vol_surface_tail_hedge`)

> **Status:** Draft mathematical specification and pure-stdlib offline reference engine (`apex/options/vol_surface_tail_hedge.py`).
> **Not registered in `docs/HL_EDGE.md`; firm trial count unchanged.**
> **Execution safety:** `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `live_order_capable = False`. Zero network calls, zero disk I/O in signal functions, zero exchange credentials or signing paths. Passing offline unit and simulation checks does **not** authorize live capital, options accounts, or order submission (`docs/GROUND_TRUTH.md` §5).

---

## 1. Scope, Units, Clock Domains, and Execution Realism

This specification defines a strictly causal, deterministic, pure Python standard-library quantitative engine implementing four tightly integrated subsystems:

1. **Black-Scholes-Merton (BSM) Analytical Pricing, Full 1st/2nd-Order Greeks & Safeguarded Implied Volatility Solver** (`Delta`, `Gamma`, `Vega`, `Theta`, `Vanna`, `Volga`, plus bounded hybrid Newton-Raphson / Brent IV inversion using only `math.erf` / `math.erfc`).
2. **Gatheral (2004) Raw SVI Volatility Surface Calibration & Static No-Arbitrage Enforcement** (pure-stdlib Zeliade quasi-explicit seeding + analytical-Jacobian damped Levenberg-Marquardt + strict butterfly `g(k) >= 0`, Roger Lee wing-slope, and calendar-spread `dw/dT >= 0` verification).
3. **25-Delta Risk-Reversal (`RR25`) & Butterfly (`BF25`) Skew Arbitrage Engine** (pure causal bar-lagged signal capturing overpriced retail call wings / extreme wing curvature with delta-neutral perpetual hedging, full bid-ask crossing, option fees, and perp re-hedging slippage).
4. **Funding-Financed OTM Put Crash Insurance Engine** (exact `Decimal`-budgeted allocation of strictly `<= 25%` of realized positive perp funding surplus into 15-delta and 25-delta OTM protective puts — zero principal borrowing, zero net carry drag, and convex left-tail payoff across `-10% / -20% / -30% / -40% / -50%` spot shocks).

### 1.1 Units, Calendar, and Sign Conventions

| Quantity | Symbol | Unit | Convention |
|---|---|---|---|
| Spot / Forward / Strike | $S, F, K$ | USD / coin | Strictly positive finite real numbers ($S, F, K > 0$). |
| Time to Expiry | $T$ (`tte`) | Years | 24/7 crypto year convention: $T = \text{tte\_days} / 365.0$ (`GROUND_TRUTH.md` §1.2, §5). |
| Risk-Free Rate / Carry Yield | $r, q$ | $\text{yr}^{-1}$ | Continuously compounded annualized rates; $F = S e^{(r-q)T}$, $df = e^{-rT}$. |
| Log-Moneyness | $k$ | Dimensionless | $k = \ln(K / F)$. OTM puts: $k < 0$; ATM forward: $k = 0$; OTM calls: $k > 0$. |
| Implied Volatility | $\sigma$ (`iv`) | $\text{yr}^{-1/2}$ | Annualized decimal (`0.65` = 65% vol). $1\text{ vol pt} = 0.01$. |
| Total Implied Variance | $w(k, T)$ | Dimensionless | $w(k, T) = \sigma^2(k, T) \cdot T$. |
| Vega | $\mathcal{V}$ | USD / $1.00$ vol | Exact $\partial V / \partial \sigma$ (divide by `100` for per-1-vol-point sensitivity). |
| Theta | $\Theta$ | USD / year | Exact $\partial V / \partial t = -\partial V / \partial T$ (divide by `365` for daily theta). |
| Perp Funding Rate | $f_t$ | Fraction / bar | Positive $f_t > 0$: longs pay shorts (`GROUND_TRUTH.md` §1.1). A short-perp carry book receives $+f_t \cdot N_{\text{carry}}$. |
| Timestamps | `event_ms`, `recv_ms`, `as_of_ms` | Epoch ms (UTC) | Exchange event time and local receipt time are kept strictly separate and never mixed (`GROUND_TRUTH.md` §0.2, §6.1). |

### 1.2 Execution Friction Model (No Mid Fills)

Per `docs/GROUND_TRUTH.md` §1.1, §1.2, and §6.2, **no option or hedge leg is ever filled at mid**. Note explicitly that Deribit and OKX options fee schedules are marked **UNVERIFIED** in `apex/venue_profiles.py` and must be confirmed against live account tiers before any paper/live venue test. Conservative base-tier defaults modeled here:

| Parameter | Deribit Default | OKX Default | Formula / Rule |
|---|---|---|---|
| Option taker / maker fee | `3.0` / `3.0` bp underlying | `3.0` / `2.0` bp underlying | $f_{\text{opt}}(S, P) = \min(\text{bp} \cdot 10^{-4} \cdot S,\; \kappa_{\text{cap}} \cdot P)$ |
| Option premium fee cap $\kappa_{\text{cap}}$ | `12.5%` (`0.125`) | `7.0%` (`0.070`) | Caps fee on cheap OTM wings |
| Option delivery / exercise fee | `1.5` bp underlying | `1.5` bp underlying | Capped at $\kappa_{\text{cap}} \cdot \text{intrinsic}$ |
| Default option half-spread | `4.0%` OTM / `1.5%` ATM (floor `2.0` bp $S$) | `4.0%` OTM / `1.5%` ATM (floor `2.0` bp $S$) | Used only when explicit `bid`/`ask` quotes are absent; explicit quotes always cross `ask` (buy) / `bid` (sell) |
| Perp delta-hedge taker fee | `4.5` bp (Hyperliquid base) | `5.0` bp (OKX base) | Charged on initial delta hedge + expected dynamic gamma re-hedging turnover |
| Perp delta-hedge slippage | `2.0` bp majors (`6.0` bp alts) | `2.0` bp majors (`6.0` bp alts) | Matches `GROUND_TRUTH.md` §1.1 backtest slippage schedule |
| Minimum order notional | `$10.00` USD | `$10.00` USD | Matches `GROUND_TRUTH.md` §1.1 `MIN_ORDER_USD` |
| Minimum option price tick | `1.0` bp underlying (`0.0001` coin) | `1.0` bp underlying | Rejects unquotable zero-price dust |

### 1.3 Fail-Closed Invariants

Every pricing, calibration, signal, and sizing entry point fails closed on:
- Any `NaN`, `Inf`, `bool`, or out-of-domain input ($S \le 0$, $K \le 0$, $T \le 0$, $\sigma \le 0$).
- Crossed or non-positive quotes (`bid <= 0` or `ask < bid`).
- Clock inversion (`recv_ms < event_ms`) or stale quotes (`recv_ms - event_ms > max_quote_age_ms` or `as_of_ms - event_ms > max_quote_age_ms`, default `30_000` ms per `GROUND_TRUTH.md` §6.1).
- Static-arbitrage-violating option prices (violating BSM no-arbitrage bounds) or SVI slices (`g(k) < 0`, Roger Lee violation, or calendar inversion).
- Future data contamination (`history_obs` containing any `event_ms >= current_obs.event_ms`).

---

## 2. Black-Scholes-Merton Pricing, Analytical Greeks & Implied Volatility

### 2.1 Normal Distribution Primitives (Pure Stdlib)

Using only `math.erf`, `math.erfc`, and `math.exp`:

$$\phi(x) = \frac{1}{\sqrt{2\pi}} e^{-x^2 / 2}$$

$$N(x) = \begin{cases} \frac{1}{2}\left(1 + \operatorname{erf}\!\left(\frac{x}{\sqrt{2}}\right)\right), & x \ge -6 \\ \frac{1}{2}\operatorname{erfc}\!\left(\frac{-x}{\sqrt{2}}\right), & x < -6 \end{cases}$$

Using `erfc` in the deep left tail avoids floating-point cancellation near $0$, preserving full IEEE-754 relative accuracy across extreme OTM wings. The inverse normal CDF $N^{-1}(p)$ uses Acklam's minimax rational approximation followed by two Halley refinement iterations (accuracy $< 10^{-15}$).

### 2.2 BSM / Black-76 Pricing & Put-Call Parity

Let $D_r = e^{-r T} = df$, $D_q = e^{-q T}$, $F = S e^{(r-q)T}$ (so $F \cdot df = S D_q$), and:

$$d_1 = \frac{\ln(F / K) + \frac{1}{2}\sigma^2 T}{\sigma\sqrt{T}}, \qquad d_2 = d_1 - \sigma\sqrt{T}$$

Option fair values:

$$C = df \cdot \left[F N(d_1) - K N(d_2)\right], \qquad P = df \cdot \left[K N(-d_2) - F N(-d_1)\right]$$

Exact Put-Call Parity holds identically for all $(S, K, T, \sigma, r, q)$:

$$C - P = F \cdot df - K \cdot df$$

### 2.3 Full Analytical 1st & 2nd-Order Greeks

Using the identity $S D_q \phi(d_1) = K D_r \phi(d_2)$:

| Greek | Definition | Call | Put |
|---|---|---|---|
| Delta ($\Delta$) | $\partial V / \partial S$ | $D_q N(d_1)$ | $-D_q N(-d_1)$ |
| Gamma ($\Gamma$) | $\partial^2 V / \partial S^2$ | $\dfrac{D_q \phi(d_1)}{S \sigma \sqrt{T}}$ | $\dfrac{D_q \phi(d_1)}{S \sigma \sqrt{T}}$ |
| Vega ($\mathcal{V}$) | $\partial V / \partial \sigma$ | $S D_q \phi(d_1)\sqrt{T}$ | $S D_q \phi(d_1)\sqrt{T}$ |
| Theta ($\Theta$) | $-\partial V / \partial T$ | $-\dfrac{S D_q \phi(d_1)\sigma}{2\sqrt{T}} + q S D_q N(d_1) - r K D_r N(d_2)$ | $-\dfrac{S D_q \phi(d_1)\sigma}{2\sqrt{T}} - q S D_q N(-d_1) + r K D_r N(-d_2)$ |
| Vanna | $\partial^2 V / (\partial S \partial \sigma)$ | $-D_q \phi(d_1) \dfrac{d_2}{\sigma}$ | $-D_q \phi(d_1) \dfrac{d_2}{\sigma}$ |
| Volga (Vomma) | $\partial^2 V / \partial \sigma^2$ | $S D_q \phi(d_1)\sqrt{T} \dfrac{d_1 d_2}{\sigma}$ | $S D_q \phi(d_1)\sqrt{T} \dfrac{d_1 d_2}{\sigma}$ |

### 2.4 Bounded Hybrid Newton-Brent Implied Volatility Solver

Given market price $V_{\text{mkt}}$:
1. Enforce strict static no-arbitrage bounds:
   - Call: $\max(F \cdot df - K \cdot df, 0) < V_{\text{mkt}} < F \cdot df$
   - Put: $\max(K \cdot df - F \cdot df, 0) < V_{\text{mkt}} < K \cdot df$
   Any price at or outside these bounds (or outside $[V(\sigma_{\min}), V(\sigma_{\max})]$) fails closed with `ValueError`.
2. Because $\partial V / \partial \sigma = \mathcal{V} > 0$ strictly, $f(\sigma) = V(\sigma) - V_{\text{mkt}}$ has a unique root inside $[\sigma_{\min}, \sigma_{\max}]$.
3. Maintain a strict sign-change bracket $[a, b]$. Starting from a Brenner-Subrahmanyam / Manaster-Koehler seed, attempt a safeguarded Newton-Raphson step $\sigma_{\text{newt}} = \sigma - f(\sigma)/\mathcal{V}(\sigma)$; whenever vega is negligible or Newton leaves $(a, b)$ or fails to contract, execute a safeguarded Brent step (inverse quadratic interpolation / secant / bisection). Convergence is guaranteed to $< 10^{-10}$ in vol across ATM and deep wings.

---

## 3. Gatheral SVI Surface Parameterization & Static No-Arbitrage

### 3.1 Raw SVI Total-Variance Model

For a single expiry $T > 0$ and forward $F > 0$, define log-moneyness $k = \ln(K / F)$ and parameters $\chi = (a, b, \rho, m, \sigma)$ with $b \ge 0$, $|\rho| < 1$, $\sigma > 0$. Setting $\Delta = k - m$ and $R = \sqrt{\Delta^2 + \sigma^2}$:

$$w(k) = a + b \left(\rho \Delta + R\right)$$

$$w'(k) = b \left(\rho + \frac{\Delta}{R}\right), \qquad w''(k) = \frac{b \sigma^2}{R^3}$$

Global minimum total variance:

$$w_{\min} = \min_{k \in \mathbb{R}} w(k) = a + b \sigma \sqrt{1 - \rho^2} > 0$$

Implied volatility is $\sigma_{\text{IV}}(k) = \sqrt{w(k) / T}$.

### 3.2 Static No-Arbitrage Conditions (`check_static_arbitrage`)

1. **No Butterfly Arbitrage (Gatheral & Jacquier 2014):**
   The Breeden-Litzenberger risk-neutral density $p(K) = e^{rT}\frac{\partial^2 C}{\partial K^2} \ge 0$ holds if and only if $w(k) > 0$ and:

   $$g(k) = \left(1 - \frac{k w'(k)}{2 w(k)}\right)^2 - \frac{(w'(k))^2}{4}\left(\frac{1}{w(k)} + \frac{1}{4}\right) + \frac{w''(k)}{2} \ge 0 \qquad \forall k$$

   Combined with **Roger Lee's (2004) asymptotic wing-slope bound**:

   $$b (1 + |\rho|) \le 2$$

2. **No Calendar-Spread Arbitrage:**
   Across any ordered expiry slices $0 < T_1 < T_2$ expressed in forward log-moneyness $k = \ln(K / F_T)$, total implied variance must be non-decreasing in maturity:

   $$\frac{\partial w(k, T)}{\partial T} \ge 0 \iff w(k, T_2) - w(k, T_1) \ge 0 \qquad \forall k$$

   along with asymptotic wing slope monotonicity:

   $$b_2(1 + \rho_2) \ge b_1(1 + \rho_1), \qquad b_2(1 - \rho_2) \ge b_1(1 - \rho_1)$$

### 3.3 Pure-Stdlib Deterministic Two-Stage SVI Calibration (`fit_svi_slice`)

1. **Stage 0 — Zeliade (2009) Quasi-Explicit Global Seeding:**
   Writing $w(k) = a + c R + d \Delta$ ($c = b$, $d = b\rho$), for each $(m, \sigma)$ on a deterministic 2D grid solve the $3 \times 3$ weighted normal equations via Gaussian elimination with partial pivoting, project onto the Roger Lee & $w_{\min} > 0$ cone, and keep the top distinct seeds.
2. **Stage 1 — Projected Damped Levenberg-Marquardt (Exact Analytical Jacobian):**
   Minimize weighted IV residuals $r_i(\chi) = \sqrt{\omega_i}(\sqrt{w(k_i)/T} - \sigma_i^{\text{mkt}})$ using the exact $N \times 5$ analytical Jacobian and pure-Python $5 \times 5$ linear solves.
3. **Stage 2 — Conditional Butterfly Arbitrage Penalty Projection:**
   When `enforce_no_arb=True` and any dense grid point violates $g(k) \ge 0$, augment residuals with smooth hinge penalties $\sqrt{\mu}\max(0, \epsilon_g - g(k_j))$ and re-converge so calibrated slices remain inside the no-arbitrage manifold.

---

## 4. 25-Delta Risk-Reversal & Butterfly Skew Arbitrage Engine

### 4.1 Exact Forward-Delta Strike Resolution on the SVI Smile

For target forward delta magnitude $\delta \in (0, 1)$, solve $d_1(k) = -k/\sqrt{w(k)} + \frac{1}{2}\sqrt{w(k)}$ via pure-stdlib Brent root-finding:
- 25-delta Call: $d_1(k_{25C}) = N^{-1}(0.25) \approx -0.67449$, $K_{25C} = F e^{k_{25C}}$.
- 25-delta Put: $d_1(k_{25P}) = N^{-1}(0.75) \approx +0.67449$, $K_{25P} = F e^{k_{25P}}$.
- 15-delta Put: $d_1(k_{15P}) = N^{-1}(0.85) \approx +1.03643$, $K_{15P} = F e^{k_{15P}}$.

Smile summary observables:

$$\text{RR}_{25} = \sigma(k_{25C}) - \sigma(k_{25P}), \qquad \text{BF}_{25} = \frac{\sigma(k_{25C}) + \sigma(k_{25P})}{2} - \sigma(0), \qquad \text{VRP} = \sigma(0) - \sigma_{\text{RV}}$$

### 4.2 Causal Lagged Signal Construction & Net-of-Friction Gate

At closed bar $t$, compute rolling mean and standard deviation of $\text{RR}_{25}$, $\text{BF}_{25}$, and $\text{VRP}$ using **strictly prior closed observations** with `event_ms < current.event_ms`:

$$z_{\text{RR}, t} = \frac{\text{RR}_{25, t} - \mu_{\text{RR}, t-1}}{\max(\text{sd}_{\text{RR}, t-1}, \epsilon)}, \qquad z_{\text{BF}, t} = \frac{\text{BF}_{25, t} - \mu_{\text{BF}, t-1}}{\max(\text{sd}_{\text{BF}, t-1}, \epsilon)}$$

- **`SHORT_RR25`** (sell 25d call, buy 25d put, delta-hedge with perp): triggered when $z_{\text{RR}, t} \ge z_{\text{entry}}$ (overpriced retail call wing).
- **`LONG_RR25`** (buy 25d call, sell 25d put, delta-hedge with perp): triggered when $z_{\text{RR}, t} \le -z_{\text{entry}}$ **only** if term structure is not in crisis backwardation (`far_atm_iv - atm_iv >= -backwardation_halt_vol`) and realized vol is not spiking.
- **`SHORT_BF25`** (defined-risk wing mean-reversion: sell 25d call + 25d put, buy 2x ATM straddle, delta-hedge): triggered when $z_{\text{BF}, t} \ge z_{\text{bf,entry}}$ and $\text{VRP}_t \ge \text{VRP}_{\min}$ and no crisis backwardation.
- **`LONG_BF25`** (buy cheap wing convexity: buy 25d call + 25d put, sell 2x ATM straddle): triggered when $z_{\text{BF}, t} \le -z_{\text{bf,entry}}$.

Every candidate structure computes **all-in friction**:
1. Option bid-ask crossing cost (buy at `ask`, sell at `bid`).
2. Venue option taker fees on every leg.
3. Initial perpetual delta-hedge cost (`(perp_taker_bp + perp_slippage_bp) * 1e-4 * |net_delta| * S`) plus expected dynamic gamma re-hedging cost over holding horizon $T_{\text{hold}}$:
   $$C_{\text{rehedge}} = (f_{\text{perp}} + s_{\text{perp}}) \cdot |\Gamma_{\text{net}}| S^2 \sigma_{\text{RV}} \sqrt{\frac{2}{\pi} T_{\text{hold}} N_{\text{rebal}}}$$

A trade is emitted **only** when expected skew/wing mean-reversion edge in USD strictly exceeds total friction (`net_expected_edge_usd > min_net_edge_usd`); otherwise the signal returns `"HOLD"` with explicit rejection diagnostics.

---

## 5. Funding-Financed OTM Put Crash Insurance Engine

### 5.1 Zero-Carry-Drag, Zero-Principal-Borrowing Budget Law

Let $F_{\text{surplus}} \in \mathbb{R}$ be the realized perp funding surplus accrued by the carry book over the prior settlement window, and let $\alpha_{\text{fund}} \in [0, 0.25]$ be the permitted funding-allocation fraction (`MAX_FUNDING_ALLOC_FRAC = 0.25` hard invariant):

$$B_{\text{hedge}} = \begin{cases} 0, & F_{\text{surplus}} \le 0 \\ \lfloor 100 \cdot \alpha_{\text{fund}} \cdot F_{\text{surplus}} \rfloor / 100, & F_{\text{surplus}} > 0 \end{cases}$$

Computed in exact `Decimal` with `ROUND_DOWN` to the cent:
- **Zero put purchase when funding surplus $\le 0$**: if $F_{\text{surplus}} \le 0$ or $B_{\text{hedge}} < \$10$, zero contracts are bought (`total_cost_usd = 0.0`).
- **Zero principal borrowing**: `total_cost_usd <= B_hedge <= 0.25 * max(F_surplus, 0)` always holds; at least `75%` of positive realized funding surplus is retained as net positive carry (`net_carry_after_hedge_usd >= 0.75 * F_surplus >= 0`), delivering **zero net carry drag**.

### 5.2 15-Delta / 25-Delta Protective Put Sizing & Convex Crash Payoff Curve

Using the arbitrage-free `SVISlice`, resolve exact 15-delta ($K_{15}$) and 25-delta ($K_{25}$) OTM puts. Each put's all-in entry cost per 1-coin contract is:

$$c_j = P_{\text{ask}}(K_j) + \min\!\left(f_{\text{taker}} \cdot S,\; \kappa_{\text{cap}} \cdot P_{\text{ask}}(K_j)\right)$$

A deterministic split search allocates $B_{\text{hedge}}$ across $(K_{15}, K_{25})$ (rounding contract quantities $q_{15}, q_{25}$ **down** to the venue contract step in `Decimal` and capping underlying notional at `max_notional_mult * E * max(G, 1)`) to maximize weighted net crash offset across severe left-tail shocks while maintaining two-wing coverage when budget allows.

For every spot shock $s \in \{-10\%, -20\%, -30\%, -40\%, -50\%\}$ with $S_s = S(1 + s)$:
- Conservative intrinsic payout net of delivery/exit fee:
  $$\Pi_{\text{gross}}(s) = \sum_{j \in \{15, 25\}} q_j \left[\max(K_j - S_s, 0) - \min\!\left(f_{\text{deliv}} S_s,\; \kappa_{\text{cap}} \max(K_j - S_s, 0)\right)\right]$$
- Net crash protection offset after premium & entry fees:
  $$\Pi_{\text{net}}(s) = \Pi_{\text{gross}}(s) - \sum_j c_j q_j$$
- Instantaneous mark-to-market crash payoff under stressed IV ($\sigma_{\text{shock}} = \sigma_j (1 + 1.5 |s|)$ at half remaining tenor) is also reported alongside conservative intrinsic payoff.
- Because OTM put payoff is piecewise-linear and convex in $-S_s$, $\Pi_{\text{net}}(s)$ exhibits strong left-tail convexity: small cost bounded by funding surplus on calm bars, accelerating to large net positive protection offset during `-30%`, `-40%`, and `-50%` black-swan crashes.

---

## 6. Causal Backtest, Mandatory Lookahead Shuffling Test & Dashboard Contract

### 6.1 Causal Backtest (`run_vol_tail_backtest`)

- Bars must be strictly ordered in `bar_close_ms`.
- At bar $t$, PnL is realized ONLY from positions decided at $\le t-1$; realized volatility uses ONLY returns $\le t$; skew z-scores use ONLY prior closed bars $< t$; funding reserve accrues ONLY realized funding $\le t$; new decisions at bar $t$ take effect on bar $t+1$.
- Stale, NaN, or static-arbitrage-violating bars fail closed (`HOLD`, no new risk opened).

### 6.2 Mandatory Lookahead Shuffling Test (`verify_no_lookahead`)

Per `docs/GROUND_TRUTH.md` §6.5:
1. Choose split index $t_0$. Perturb and deterministically shuffle all future bars $t > t_0$ (spot, SVI parameters, funding).
2. Re-run `run_vol_tail_backtest`. Every bar record $0 \le t \le t_0$ (signals, z-scores, hedge sizing, PnL, equity) MUST remain **bit-for-bit identical** (`max_abs_diff == 0.0`).
3. Truncating the input series to `bars[:t_0 + 1]` must also yield bit-for-bit identical records `0 .. t_0`.

### 6.3 APEX Terminal `Markets › Options` Dashboard Payload (`build_options_dashboard_payload`)

Returns a secret-free, strictly RFC-8259 JSON-compliant dictionary (`json.dumps(..., allow_nan=False)`) carrying `execution_mode = "PAPER_SHADOW_ONLY"`, `live_order_capable = False`, `venue_fee_verified = False`, static-arbitrage audit report, SVI term-structure & smile grid, causal skew-arbitrage signal, funding-financed tail-hedge plan with `-10% / -20% / -30% / -40% / -50%` crash payoff curve, backtest summary, lookahead audit, and deterministic `payload_sha256`.

### 6.4 Research Promotion Gate (Not Yet Run)

Before any historical Deribit/OKX options backtest or forward shadow run:
1. Main agent registers the hypothesis, exact dev/holdout split, double-cost stress, one-day-late degradation test, and `PORTFOLIO_GATES` in `docs/HL_EDGE.md` and increments `apex/trials.py`.
2. Venue option fee schedules, tick/lot precision, and margin rules are verified directly from venue documentation (`GROUND_TRUTH.md` §1.2).
3. Live execution remains explicitly unauthorized until owner approval.
