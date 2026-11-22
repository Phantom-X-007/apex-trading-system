# Pre-Registration & Mathematical Specification: `vol_dispersion_rv` — Volatility Surface, Funding-Implied Variance & Cross-Asset Dispersion Engine

**Status:** DRAFT pre-registration only (`docs/pending/STRAT_VOL_DISPERSION_RV.md`). Not merged into `docs/HL_EDGE.md`, firm trial count in `apex/trials.py` unchanged, not executed on real market data or holdout periods, no live order path.
**Implementation:** [`apex/strategies/vol_dispersion_rv.py`](../../apex/strategies/vol_dispersion_rv.py) (pure causal Python: stdlib + `numpy`/`pandas` only; zero I/O, zero network, zero key/wallet access).
**Verification Suite:** [`tests/test_vol_dispersion_rv.py`](../../tests/test_vol_dispersion_rv.py) (offline synthetic tests, bit-for-bit lookahead perturbation invariance, shuffled-label null controls, static zero-I/O safety).

---

## 1. Executive Hypothesis & Portfolio Role

Crypto perpetual and options markets exhibit two persistent, structurally linked volatility inefficiencies that degrade standalone directional and carry books when traded naively:

1. **Regime-Dependent Cross-Asset Dispersion vs. Contagion (Sleeve A):**
   In calm and idiosyncratic regimes, single-name altcoin perpetuals exhibit wide idiosyncratic return dispersion and persistent funding-rate dispersion relative to the BTC/ETH macro anchor, while average pairwise correlation $\bar{\rho}_t$ and PCA absorption ratio $AR_t$ remain low. Providing liquidity via beta-neutral cross-sectional mean-reversion and funding carry earns positive risk-adjusted spread. However, during macro deleveraging cascades, cross-asset correlation spikes toward $1.0$, idiosyncratic dispersion collapses, and both cross-sectional mean-reversion and carry suffer synchronized left-tail drawdowns. Gating exposure smoothly on causal $(\bar{\rho}_t, AR_t, \text{DS}_t)$ — harvesting idiosyncratic MR + carry in `IDIOSYNCRATIC_DISPERSION` while automatically de-levering and pivoting to beta-neutral crash-convexity relative trend in `MACRO_CONTAGION` — harvests dispersion premium without catastrophic contagion blowups.
2. **Funding-Implied Volatility Risk Premium (VRP) with Convex Tail Protection (Sleeve B):**
   Implied volatility on crypto options (and its perpetual-funding-implied variance proxy during speculative leverage surges) structurally trades above subsequent realized volatility in calm regimes due to retail/institutional demand for directional gamma and crash insurance. Naive short-vol harvesting fails fatally in gap crashes. Delta-hedging short ATM straddles within an optimal Whalley-Wilmott rebalance band while continuously funding long OTM crash puts out of carry income — and closing the short-vol core strictly causally upon realized-vol spike or drawdown stress — converts fragile short gamma into a bounded-risk carry + left-tail convexity sleeve.

### Counterparties & Economic Mechanism

- **Sleeve A counterparty:** Over-leveraged directional altcoin chasers paying extreme perpetual funding and pushing idiosyncratic prices away from beta-implied fair value during calm/dispersed regimes; panic liquidators driving correlated single-factor flow during contagion.
- **Sleeve B counterparty:** Directional options buyers overpaying for near-dated implied variance in calm contango markets, while our long OTM wing transfers extreme crash tail risk back to dealers/market-makers before liquidity evaporates.

---

## 2. Clock Conventions, Causality & Risk Envelope (`GROUND_TRUTH.md` §2, §4, §6)

- **Time zone:** Naive UTC everywhere. Daily bars are cut at `00:00 UTC` and labelled by bar **open** time; bar $t$ closes at $t + 1\text{d}$ (`00:00 UTC` of $t + 1$).
- **Closed-bar causality:** Every estimator, beta, PCA eigendecomposition, regime label, option strike, and target weight computed at bar $t$ uses **strictly** data with index $\le t$.
- **Execution lag:** Target weights $w_t$ decided at bar $t$ close are held over interval $(t \to t+1)$ and earn return $r_{t+1}$ and funding $f_{t+1}$.
- **Arrival latency:** Because archive funding datasets (e.g., Binance daily funding sums per `GROUND_TRUTH.md §6.1`) arrive with a 1-day publication lag, Sleeve A's default `funding_lag = 1` shifts observed funding by one bar before forming the carry signal (set `funding_lag = 0` only on real-time closed-hour Hyperliquid funding feeds where hourly settlements are known at close).
- **Annualization:** Crypto trades 24/7, so daily volatility annualizes by $\sqrt{A}$ with $A = 365.0$.
- **Sign conventions:**
  - Returns $r_{i,t}$: per-bar asset returns (simple or log returns; backtest accounting uses simple bar returns).
  - Funding $f_{i,t}$: per-bar funding rate as published; **a long pays $f_{i,t} \cdot \text{notional}$ when $f_{i,t} > 0$**, a short receives (`funding_pnl_t = -sum_i held_{i,t} * f_{i,t}`, per `GROUND_TRUTH.md §1.1`).
- **Risk limits (Mainnet Pilot alignment, `GROUND_TRUTH.md §4`):**
  - Single-coin cap: $|w_{i,t}| \le c_{\max} = 0.05$ (5% of equity per coin).
  - Portfolio gross cap: $\sum_i |w_{i,t}| \le G_{\max} = 2.0$ (2.0x gross).
  - Dollar neutrality: $\sum_i w_{i,t} = 0$.
  - Index beta neutrality: $\sum_i \hat{\beta}_{i,t} w_{i,t} = 0$.
  - Account-level hard kill switches (enforced outside pure signal module by OMS/risk layer): 10% max drawdown from peak, 3% daily loss limit, `MARGIN_MAX = 0.80`, `HALT` / `FLATTEN` only reduce risk.

---

## 3. Mathematical Specification

### 3.1 Strictly Causal Range-Based Volatility Estimators

For OHLC bars $(O_s, H_s, L_s, C_s)$ with $H_s \ge L_s > 0$, $O_s > 0$, $C_s > 0$, trailing window $W \ge 1$, and annualization constant $A = 365$:

1. **Parkinson (1980) High-Low Volatility:**
   $$v^{\text{PK}}_s = \frac{1}{4 \ln 2} \left(\ln \frac{H_s}{L_s}\right)^2, \qquad \hat{\sigma}^{\text{PK}}_t = \sqrt{A \cdot \frac{1}{W} \sum_{s=t-W+1}^{t} v^{\text{PK}}_s}$$
   Under continuous driftless GBM, $\mathbb{E}[v^{\text{PK}}_s] = \sigma^2 \Delta t$ with ~5.2x efficiency over close-to-close variance.

2. **Garman-Klass (1980) OHLC Volatility:**
   $$u_s = \ln \frac{H_s}{L_s}, \qquad c_s = \ln \frac{C_s}{O_s}, \qquad v^{\text{GK}}_s = \frac{1}{2} u_s^2 - (2 \ln 2 - 1) c_s^2$$
   $$\hat{\sigma}^{\text{GK}}_t = \sqrt{A \cdot \max\!\left(0,\; \frac{1}{W} \sum_{s=t-W+1}^{t} v^{\text{GK}}_s\right)}$$
   Because $H_s \ge \max(O_s, C_s) \ge \min(O_s, C_s) \ge L_s$ implies $|c_s| \le u_s$ and $2 \ln 2 - 1 \approx 0.3863 < 0.5$, every valid bar has $v^{\text{GK}}_s \ge (1.5 - 2 \ln 2) u_s^2 \ge 0$, with $\mathbb{E}[v^{\text{GK}}_s] = \sigma^2 \Delta t$ and ~7.4x efficiency over close-to-close variance.

---

### 3.2 Sleeve A — Cross-Asset Correlation & Dispersion Regime Engine

At bar $t$, let $X_t = R[t - W + 1 : t + 1]$ be the strictly causal trailing $W$-bar return matrix (default $W = 30$) restricted to assets with $\ge 80\%$ finite observations in the window and sample standard deviation $> 10^{-12}$. Let $N_t$ be the number of valid assets.

1. **Causal Rolling Average Pairwise Correlation ($\bar{\rho}_t$):**
   Let $C_t \in \mathbb{R}^{N_t \times N_t}$ be the sample Pearson correlation matrix of $X_t$. Then:
   $$\bar{\rho}_t = \frac{1}{N_t (N_t - 1)} \sum_{i \neq j} C_{t,ij} = \frac{\mathbf{1}^\top C_t \mathbf{1} - N_t}{N_t (N_t - 1)} \in \left[-\frac{1}{N_t - 1},\; 1\right]$$

2. **Causal PCA Absorption Ratio ($AR_t$):**
   Using the standardized correlation matrix $C_t$ (so a single extreme-volatility altcoin cannot artificially dominate covariance trace), let $\lambda_1 \ge \lambda_2 \ge \dots \ge \lambda_{N_t} \ge 0$ be the sorted eigenvalues of $C_t$, with $\sum_{j=1}^{N_t} \lambda_j = N_t$. Using the effective sample rank $\min(N_t, W - 1)$ so broad universes with $N_t > W - 1$ do not saturate rank, set $k = \max(1, \lfloor f \cdot \min(N_t, W - 1) \rfloor)$ (default $f = 0.20$):
   $$AR_t = \frac{1}{N_t} \sum_{j=1}^{k} \lambda_j \in \left[\frac{k}{N_t},\; 1\right]$$
   Higher $AR_t$ indicates returns collapsing onto a few macro factors ("one trade" systemic fragility).

3. **Single-Name vs. Index Realized Volatility & Variance Dispersion Spread:**
   Let $r_{\text{idx}}$ be the resolved index column (`index_col = "BTC"` by default, or BTC/ETH basket if specified, with causal equal-weight cross-section fallback if absent). Annualised index realized volatility is $\hat{\sigma}_{\text{idx}, t} = \text{sd}(r_{\text{idx}, [t-W+1:t]}) \sqrt{A}$. For the single-name universe $\mathcal{S}_t$ (valid non-index assets when $|\mathcal{S}_t| \ge 2$, else all valid assets) with weights $w_i = 1 / |\mathcal{S}_t|$ ($\sum_i w_i = 1$):
   $$\text{weighted\_single\_vol}_t = \sum_{i \in \mathcal{S}_t} w_i \hat{\sigma}_{i, t}$$
   $$\text{dispersion\_spread}_t = \sum_{i \in \mathcal{S}_t} w_i \hat{\sigma}_{i, t} - \hat{\sigma}_{\text{idx}, t}$$
   $$\text{variance\_spread}_t = \sum_{i \in \mathcal{S}_t} w_i \hat{\sigma}_{i, t}^2 - \hat{\sigma}_{\text{idx}, t}^2$$
   Both vol-space (`dispersion_spread`, units: annualised vol) and variance-space (`variance_spread`, units: annualised variance) spreads are emitted causally.

4. **Dispersion Regime Classification:**
   With fixed pre-registered thresholds $(\rho_{\text{low}} = 0.35,\; \rho_{\text{high}} = 0.65,\; AR_{\text{low}} = 0.60,\; AR_{\text{high}} = 0.75,\; \text{DS}_{\min} = 0.0)$:
   - **`MACRO_CONTAGION`**: $\bar{\rho}_t \ge \rho_{\text{high}}$ **or** $AR_t \ge AR_{\text{high}}$.
   - **`IDIOSYNCRATIC_DISPERSION`**: not `MACRO_CONTAGION`, **and** $\bar{\rho}_t \le \rho_{\text{low}}$, **and** $AR_t \le AR_{\text{low}}$, **and** $\text{dispersion\_spread}_t > \text{DS}_{\min}$.
   - **`NORMAL`**: all intermediate states (and warmup rows before $W - 1$).

5. **Smooth Regime Scaling, Alpha Blending & Exact Beta-Neutral Allocation:**
   - **Causal Rolling Beta:** For each valid asset $i$,
     $$\hat{\beta}_{i,t} = \operatorname{clip}\!\left(\frac{\operatorname{Cov}(r_{i,[t-W+1:t]},\, r_{\text{idx},[t-W+1:t]})}{\operatorname{Var}(r_{\text{idx},[t-W+1:t]})},\; -3.0,\; 5.0\right)$$
     (with $\hat{\beta}_{\text{idx}, t} = 1.0$).
   - **Sub-Alphas (cross-sectionally z-scored across valid assets at bar $t$):**
     - *Funding Carry:* $z^{\text{carry}}_{i,t} = -\operatorname{zscore}_{\text{xs}}\!\left(\frac{1}{L_f} \sum_{s=t-L_f+1}^{t} f_{i, s - \ell}\right)$ with $L_f = 7$, arrival lag $\ell = 1$ (short positive-funding longs, long negative-funding shorts).
     - *Idiosyncratic Mean-Reversion:* $r^{\text{idio}}_{i,t} = \sum_{s=t-L_m+1}^{t} (r_{i,s} - \hat{\beta}_{i,t} r_{\text{idx},s})$ with $L_m = 5$; $z^{\text{mr}}_{i,t} = -\operatorname{zscore}_{\text{xs}}(r^{\text{idio}}_{i,t})$.
     - *Dispersion Alpha:* $a^{\text{disp}}_{i,t} = (0.55\, z^{\text{carry}}_{i,t} + 0.45\, z^{\text{mr}}_{i,t}) / \max(\hat{\sigma}_{i,t}, 0.05)$.
     - *Crash-Convexity Cross-Sectional Trend:* $z^{\text{trend}}_{i,t} = +\operatorname{zscore}_{\text{xs}}\!\left(\frac{\sum_{s=t-L_{\text{tr}}+1}^{t} r_{i,s}}{\max(\hat{\sigma}_{i,t}, 0.05)}\right)$ with $L_{\text{tr}} = 20$; $a^{\text{trend}}_{i,t} = z^{\text{trend}}_{i,t} / \max(\hat{\sigma}_{i,t}, 0.05)$.
   - **Smooth Continuous Regime Multiplier $g_t \in [g_{\min}, 1.0]$ and Trend Shift $\theta_t \in [0, 1]$:**
     Define normal stress $s_t = \max\!\left(\operatorname{clip}\!\left(\frac{\bar{\rho}_t - \rho_{\text{low}}}{\rho_{\text{high}} - \rho_{\text{low}}}, 0, 1\right),\; \operatorname{clip}\!\left(\frac{AR_t - AR_{\text{low}}}{AR_{\text{high}} - AR_{\text{low}}}, 0, 1\right)\right)$ and excess contagion intensity $c_t = \operatorname{clip}\!\left(\max\!\left(\frac{\bar{\rho}_t - \rho_{\text{high}}}{1 - \rho_{\text{high}}},\; \frac{AR_t - AR_{\text{high}}}{1 - AR_{\text{high}}}\right), 0, 1\right)$.
     - Gross multiplier ($g_{\text{mid}} = 0.55,\; g_{\min} = 0.15$):
       - In `IDIOSYNCRATIC_DISPERSION`: $g_t = 1.0$.
       - In `NORMAL`: $g_t = (1.0 - (1.0 - g_{\text{mid}}) s_t) \cdot (1.0 \text{ if } \text{DS}_t > 0 \text{ else } 0.85)$.
       - In `MACRO_CONTAGION`: $g_t = g_{\text{mid}} - (g_{\text{mid}} - g_{\min})\, c_t$, smoothly cutting gross down to $0.15\times$ as $\bar{\rho}_t, AR_t \to 1$.
     - Alpha blend weight on crash-convexity trend:
       - $\theta_t = 0.0$ in `IDIOSYNCRATIC_DISPERSION`, $\theta_t = 0.25\, s_t$ in `NORMAL`, and $\theta_t = 0.25 + 0.75\, c_t$ in `MACRO_CONTAGION`.
     - Combined raw signal: $u_{i,t} = (1 - \theta_t)\, a^{\text{disp}}_{i,t} + \theta_t\, a^{\text{trend}}_{i,t}$.
   - **Exact Constraint Projection (Dykstra's Algorithm):**
     Let $S_t = \{w \in \mathbb{R}^{N_t} : \mathbf{1}^\top w = 0,\; \hat{\beta}_t^\top w = 0\}$ and $B = [-c_{\max}, c_{\max}]^{N_t}$. Project the target-scaled signal onto $S_t \cap B$ via Dykstra's alternating projection, enforce exact $S_t$ projection and uniform rescaling to respect $c_{\max}$ and $G_{\max}$, obtaining full-size feasible weights $w^{\text{full}}_t$. Apply the smooth regime multiplier:
     $$w_t = g_t \cdot w^{\text{full}}_t$$
     Because uniform positive scaling preserves linear subspaces and tightens box/$\ell_1$ bounds, $w_t$ simultaneously satisfies $\mathbf{1}^\top w_t = 0$, $\hat{\beta}_t^\top w_t = 0$, $|w_{i,t}| \le c_{\max}$, and $\|w_t\|_1 \le g_t G_{\max}$ to machine precision.

---

### 3.3 Sleeve B — Funding-Implied VRP & Tail-Convexity Overlay

1. **Exact Black-Scholes Pricing & Greeks ($S > 0, K > 0, T > 0, \sigma > 0$):**
   $$d_1 = \frac{\ln(S/K) + (r + \tfrac{1}{2}\sigma^2)T}{\sigma \sqrt{T}}, \qquad d_2 = d_1 - \sigma\sqrt{T}$$
   $$C = S \Phi(d_1) - K e^{-rT} \Phi(d_2), \qquad P = K e^{-rT} \Phi(-d_2) - S \Phi(-d_1)$$
   Exact put-call parity: $C - P = S - K e^{-rT}$.
   $$\Delta_C = \Phi(d_1),\quad \Delta_P = \Phi(d_1) - 1,\quad \Gamma = \frac{\phi(d_1)}{S \sigma \sqrt{T}},\quad \mathcal{V} = S \phi(d_1)\sqrt{T}$$
   $$\Theta_C = -\frac{S \phi(d_1)\sigma}{2\sqrt{T}} - r K e^{-rT} \Phi(d_2), \qquad \Theta_P = -\frac{S \phi(d_1)\sigma}{2\sqrt{T}} + r K e^{-rT} \Phi(-d_2)$$
   At $T \le 0$ or $\sigma \le 0$, prices collapse continuously to intrinsic value $\max(0, S-K)$ / $\max(0, K-S)$ with step deltas and zero $\Gamma, \mathcal{V}, \Theta$.

2. **Causal Funding-Implied Volatility Proxy (Optional when Options Surface Absent):**
   $$\hat{\sigma}^{\text{IV,proxy}}_t = \operatorname{clip}\!\left(\hat{\sigma}^{\text{RV}}_t + \text{base\_vrp} + \kappa_f \cdot \left|\overline{f}_{t-\ell}\right| \cdot A,\; \sigma_{\min},\; \sigma_{\max}\right)$$
   where $\hat{\sigma}^{\text{RV}}_t$ is causal Garman-Klass or Parkinson volatility and $\overline{f}_{t-\ell}$ is lagged rolling mean funding.

3. **Causal Regime & Portfolio Structure:**
   At bar $t$ close, compute causal realized volatility $\hat{\sigma}^{\text{RV}}_t$ (Garman-Klass if OHLC supplied, Parkinson if HL supplied, else 30-day close-to-close), short-horizon realized vol $\hat{\sigma}^{\text{RV,short}}_t$ (7-day), trailing 14-day drawdown $\text{DD}_{14,t} = S_t / \max_{s \in [t-13,t]} S_s - 1$, and $\text{VRP}_t = \sigma^{\text{IV}}_t - \hat{\sigma}^{\text{RV}}_t$.
   - **`CRASH_CONVEXITY`** (stress): $\hat{\sigma}^{\text{RV,short}}_t > 1.50 \cdot \hat{\sigma}^{\text{RV}}_t$ **or** $\text{DD}_{14,t} \le -0.15$.
     - Immediately close any short ATM straddle and unwind its delta hedge to zero (eliminating short gamma and short vega).
     - Hold **only** the long OTM crash put (`wing_ratio = 1.5x` of `notional_frac`, 15-delta 30 DTE), monetizing and rolling whenever $|\Delta_{\text{wing}}| \ge 0.50$ or $\text{DTE} \le 7$.
   - **`CARRY_VRP`** (calm with positive VRP): not stressed **and** $\text{VRP}_t \ge 0.02$.
     - Hold short $1\times$ ATM straddle (short ATM call + short ATM put, $K = S_t$, 30 DTE, rolled at $\text{DTE} \le 7$) paired with long `wing_ratio = 1.5x` 15-delta 30 DTE crash put funded out of straddle carry.
     - Maintain underlying delta hedge $h_t$ using a **Whalley-Wilmott reflecting no-trade band** (`hedge_band = 0.10` dimensionless net delta per unit notional):
       Let $e_t = (\Delta^{\text{opt}}_t + h_{t-1}) \cdot \frac{S_t}{\text{notional\_frac}}$.
       - If $|e_t| \le b$: trade $0$ (zero rebalance turnover).
       - If $e_t > b$: trade $\Delta h_t = -(e_t - b) \cdot \frac{\text{notional\_frac}}{S_t}$ (reflect back to $+b$).
       - If $e_t < -b$: trade $\Delta h_t = -(e_t + b) \cdot \frac{\text{notional\_frac}}{S_t}$ (reflect back to $-b$).
   - **`FLAT`**: not stressed and $\text{VRP}_t < 0.02$; close short straddle and unwind hedge (retain zero short gamma).

4. **Mark-to-Market PnL Decomposition (Strictly Causal over $t-1 \to t$):**
   $$\text{gross\_pnl}_t = \underbrace{-u^{\text{str}}_{t-1}(V^{\text{str}}_t - V^{\text{str}}_{t-1})}_{\text{straddle\_pnl}_t} + \underbrace{u^{\text{wing}}_{t-1}(V^{\text{wing}}_t - V^{\text{wing}}_{t-1})}_{\text{wing\_pnl}_t} + \underbrace{h_{t-1}(S_t - S_{t-1})}_{\text{hedge\_pnl}_t}$$
   $$\text{net\_pnl}_t = \text{gross\_pnl}_t - \text{option\_cost}_t - \text{hedge\_cost}_t$$
   For a delta-hedged short straddle over small $\Delta t$, expected carry scales with $\frac{1}{2}|\Gamma|S^2((\sigma^{\text{IV}})^2 - (\sigma^{\text{RV}})^2)\Delta t$ minus wing decay and rebalancing friction.

---

## 4. Execution Cost Model & Venue Notes (`GROUND_TRUTH.md` §1.1, §1.2)

### 4.1 Hyperliquid Perpetuals (Sleeve A Execution & Optional Perp Delta Hedge)
- **Taker / maker fee (base tier):** `4.5 bp` taker, `1.5 bp` maker (`GROUND_TRUTH.md §1.1`; unverified in `venue_profiles.py`, must be confirmed before live deployment). Backtests assume conservative taker fills (`4.5 bp`).
- **Tiered slippage per side:** `2.0 bp` on the top 10 coins by trailing 30-day USD volume, `6.0 bp` on all other eligible coins (conservative default `6.0 bp` when liquidity tier mask is unavailable).
- **Funding:** Hourly settlement on Hyperliquid; long pays `rate * notional` when positive; floor `0.00125%/h` (`10.95%/yr`), cap `4%/h`.
- **Venue mechanics (enforced in OMS, not signal layer):** 5 significant figures tick precision, venue `amount_to_precision`, `$10` minimum notional, market IOC within 0.5% / 1% price band, zero builder fee (`CCXT_QUIET`).

### 4.2 Deribit Options (Sleeve B Execution Notes)
- **Option fee schedule notes:** Base tier `3.5 bp` taker / `1.5 bp` maker of underlying notional, capped at `12.5%` of option premium:
  $$\text{fee}_{\text{opt}} = \min\!\left(\text{fee\_bp} \cdot 10^{-4} \cdot S_t,\; 0.125 \cdot P_{\text{opt}}\right)$$
  **Verification caveat (`GROUND_TRUTH.md §1.2`):** Deribit has `order_path = "none"` in APEX and its options fee schedule is explicitly **UNVERIFIED** in `apex/venue_profiles.py` (which lists only 8h perp funding and 5.0/0.0 bp unverified). Confirm the live Deribit fee schedule and USDC-vs-coin margin mode before any paper or live execution test.
- **Option bid-ask & slippage:** Modeled linearly in `slip_bp` (`5.0 bp` default) combining underlying-scaled and premium-scaled spread friction:
  $$\text{slip}_{\text{opt}} = (\text{slip\_bp} \cdot 10^{-4}) \cdot (0.5\, S_t + 40.0\, P_{\text{opt}})$$
  (equals ~3–6% half-spread on ATM/OTM options at `slip_bp = 5.0`, and identically `0` when `slip_bp = 0`).
- **Delta-hedge rebalance cost:** One-way cost on underlying traded notional $|\Delta h_t| S_t$:
  $$\text{hedge\_cost}_t = |\Delta h_t| S_t \cdot (\text{fee\_bp}_{\text{hedge}} + \text{slip\_bp}) \cdot 10^{-4}$$
  (defaults to `fee_bp` for unified sensitivity sweeps, with optional `perp_fee_bp = 4.5` override for Hyperliquid cross-venue delta hedging).
- **Stress test:** Every backtest evaluation MUST also report `2x` cost (`cost_mult = 2.0` / doubled `fee_bp` and `slip_bp`) and `1-day-late` execution (`signal_lag = 1`).

---

## 5. Honest Failure Modes

1. **Correlation-to-1 Contagion & Rolling-Window Lag (Sleeve A):**
   A 30-day rolling window reacts gradually to a sudden Day-1 exogenous shock (e.g., exchange insolvency, stablecoin depeg, weekend flash crash). During the first 1–3 days before $\bar{\rho}_t$ and $AR_t$ cross $(\rho_{\text{high}}, AR_{\text{high}})$, Sleeve A can still carry full idiosyncratic mean-reversion/carry exposure directly into a one-factor liquidation wave. In addition, altcoin betas estimated over calm windows frequently jump nonlinearly upward during crashes, causing temporary residual beta leakage even on nominally beta-neutral weights.
2. **Gamma Squeeze & Discrete Gap Risk on Short Vol (Sleeve B):**
   Daily delta hedging assumes continuous price paths. A sudden $\pm 20\%$ gap (flash crash or violent short-squeeze rally) realizes $\frac{1}{2}\Gamma(\Delta S)^2$ loss before a single hedge executes, while implied volatility spikes simultaneously (negative vega mark-to-market loss). While the 1.5x 15-delta crash put protects the left tail, the short ATM call has **unbounded right-tail gamma exposure** during vertical short-squeeze rallies unless paired with an upside call wing or strict stop-loss; and bid-ask spreads on Deribit widen 3–5x during panics precisely when the short straddle must be closed and the delta hedge unwound.
3. **Deribit Inverse (Coin-Margined) Margin Convexity (Sleeve B):**
   Standard Deribit BTC/ETH options are inverse-settled in BTC/ETH collateral rather than USDC. During a $-40\%$ BTC spot crash, collateral USD value falls $-40\%$ at the exact moment short-put liability in BTC terms grows nonlinearly as $(K - S)/S = K/S - 1$ (convex in $1/S$). This creates accelerated liquidation / auto-deleveraging risk even when USD-denominated Black-Scholes simulation looks solvent. Production deployment MUST either run on USDC-settled linear options or apply an explicit coin-margin stress haircut ($2\times$ initial margin buffer + hard wing coverage).
4. **Funding-Implied Variance Proxy Decoupling:**
   Perpetual funding reflects directional spot-perp leverage imbalance, not pure variance pricing. In choppy two-way crashes with flat or negative funding, a funding-based IV proxy can understate true options IV, triggering false VRP signals. Real Deribit historical options surface data is mandatory before any real-data development run of Sleeve B.
5. **Range-Estimator Bias Under Microstructure Noise & Jumps:**
   Parkinson and Garman-Klass assume continuous GBM with zero jumps and frictionless sampling. On thinner altcoin perps, bid-ask bounce and isolated liquidation wicks bias range-based volatility upward (potentially understating VRP), while discrete-interval sampling biases it slightly downward on quiet bars.
6. **Unpriced Venue Tail Risks (`GROUND_TRUTH.md §1.1`):**
   Auto-deleveraging (ADL), oracle-vs-mark divergence, perp delistings, and cross-venue margin transfer latency (between Deribit options and Hyperliquid perp hedges) are not captured in single-venue daily simulations.

---

## 6. Pre-Registration Controls, Validation Protocol & Kill Criteria (`GROUND_TRUTH.md` §5)

### 6.1 Data Splits & Single-Use Holdout Discipline
- **Sleeve A (Perp Universe):** Development `2022-03-01` to `2024-12-31`; locked single-use holdout `2025-01-01` to `2026-09-30` (matching `hl_multi` / `dispersion_rev`).
- **Sleeve B (Options Surface):** Requires verified Deribit historical options surface dataset; Development `2021-01-01` to `2024-06-30`; locked single-use holdout `2024-07-01` to `2026-09-30` (matching `strat_vol_tail_overlay.md`).
- **Holdout Guard:** Holdout is opened **at most once**, strictly after development passes ALL gates, recorded via `apex.validation.holdout.open_once` (or `HoldoutGuard`) prior to reading holdout data.

### 6.2 Mandatory Controls (Before Any Real-Data Claim)
1. **Bit-for-Bit Lookahead Shuffling Invariance:** Mutating any input strictly after cutoff $t_{\text{cut}}$ must leave every estimator, metric, regime, weight, and simulated PnL at $\le t_{\text{cut}}$ bit-for-bit identical.
2. **Shuffled-Label Null Control:** Randomly permuting cross-sectional / temporal return & funding labels across $\ge 50$ deterministic draws must produce mean net Sharpe $\le 0$ and gross mean return indistinguishable from zero; the real signal must exceed the 95th percentile of the null.
3. **Unconditional / Ungated Ablation:** Sleeve A must beat the ungated (constant-gross) MR+carry baseline on either Sharpe or crash drawdown at matched volatility; Sleeve B must reduce worst-week and max drawdown by $\ge 30\%$ relative to an unhedged short-straddle baseline during stress periods.

### 6.3 Pass Bar & Pre-Registered Kill Criteria
Passing requires ALL of `PORTFOLIO_GATES` (`GROUND_TRUTH.md §5`) plus sleeve-specific hurdles:
- **Standard gates (development):** Net Sharpe (365d) $> 0.75$, Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ evaluated at live firm `REGISTRY_TRIALS` (`FIRM_SR_SD = 0.91`), block-bootstrap 95th-percentile max drawdown $< 25\%$, $\ge 100$ trades, positive net Sharpe under `1-day-late` execution AND `2x` costs, shuffled-label control mean $\le 0$.
- **Holdout survival:** Net Sharpe $> 0.50$, positive at `1-day-late` and `2x` cost, max drawdown $< 25\%$.
- **Overlay bar (Sleeve B combined with carry):** Reduces worst-week and max drawdown of combined carry + overlay by $\ge 30\%$ in crash regimes while costing $\le 1.5\%/\text{yr}$ net drag (or positive standalone net Sharpe) at realistic Deribit spreads and double cost.
- **Immediate Kill Criteria (retire without tuning):**
  1. Any violation of lookahead invariance or non-zero edge on shuffled labels (indicates code bug / leakage).
  2. Net Sharpe $\le 0$ at `2x` execution costs or `1-day-late` execution on development.
  3. Failure of `MACRO_CONTAGION` gating to reduce left-tail CVaR-5% relative to ungated Sleeve A.
  4. Unbounded right-tail squeeze loss exceeding $15\%$ of sleeve equity in a single week on Sleeve B (requires mandatory upside call-wing cap before re-registration as a new trial).
  5. Holdout failure (logged honestly as `FAILS HOLDOUT`; zero post-hoc threshold tuning on holdout).

### 6.4 Registration & Authorization Boundary
- **Cluster count:** Two distinct trial clusters upon merge into `docs/HL_EDGE.md` (1 cluster for Sleeve A `vol_dispersion_rv_sleeve_a`, 1 cluster for Sleeve B `vol_dispersion_rv_sleeve_b`), raised only by the main agent when merged.
- **No capital authorization:** Passing development and holdout earns **only** a forward paper shadow run, never live capital, order routing, or limit changes without explicit owner authorization.
