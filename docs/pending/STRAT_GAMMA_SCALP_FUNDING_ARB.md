# Pre-Registration & Mathematical Specification: `gamma_scalp_funding_arb` — Volatility-Harvesting Options Skew, Whalley-Wilmott/Zakamouline Gamma-Scalping & Perp Funding-Convexity Engine

**Status:** DRAFT pre-registration only (`docs/pending/STRAT_GAMMA_SCALP_FUNDING_ARB.md`). Not merged into `docs/HL_EDGE.md`, firm trial count in `apex/trials.py` unchanged, not executed on real market data or holdout periods, zero live order path.
**Implementation:** [`apex/strategies/gamma_scalp_funding_arb.py`](../../apex/strategies/gamma_scalp_funding_arb.py) (pure deterministic offline Python: stdlib + `numpy` + `scipy` only; zero network, zero disk I/O, zero RNG, zero signing/credentials).
**Verification Suite:** [`tests/test_gamma_scalp_funding_arb.py`](../../tests/test_gamma_scalp_funding_arb.py) (finite-difference Greek proofs, Whalley-Wilmott $\lambda^{1/3}$ scaling & fee-saving proofs, RV-vs-IV economics, dynamic perp-vs-future hedge switching, exact zero-residual PnL attribution identity, mandatory `GROUND_TRUTH.md §6.5` bit-for-bit lookahead invariance, AST zero-I/O audit).

---

## 1. Executive Hypothesis & Economic Mechanism

Crypto options and perpetual markets continuously misprice the coupling between **realized path convexity** ($\Gamma$), **implied volatility skew/smile convexity** ($\text{RR}_{25}, \text{BF}_{25}$), and **perpetual funding carry** ($f_t$):

1. **Two-Sided Realized vs. Implied Volatility Harvesting (Gamma-Scalping vs. Capped VRP):**
   - When realized volatility exceeds implied volatility ($\hat{\sigma}_{\text{RV}} > \sigma_{\text{imp}}$) or leveraged funding imbalances signal impending liquidation cascades, owning convexity (`LONG_GAMMA` via ATM straddles) and systematically delta-scalping earns $\frac{1}{2}\Gamma S^2 (r_t^2 - \sigma_{\text{imp}}^2 \Delta t) > 0$.
   - Conversely, in calm contango regimes where implied volatility structurally trades rich to realized volatility ($\sigma_{\text{imp}} \gg \hat{\sigma}_{\text{RV}}$) and funding is muted, selling ATM straddles paired with **mandatory OTM crash-put and upside-call wings** (`SHORT_VRP_CAPPED`) harvests variance risk premium without unbounded gap-crash or short-squeeze tail exposure.
2. **Fee-Optimal Whalley-Wilmott / Zakamouline Delta Re-Hedging:**
   - Naive bar-by-bar delta hedging at crypto perp taker + spread costs ($\lambda \approx 6.5\text{ bp}$ on Hyperliquid top-10 perps; higher on thinner coins) bleeds away realized gamma edge through excessive rebalance turnover.
   - Using the exact asymptotic Whalley-Wilmott (1997) / Zakamouline (2006) no-trade reflecting band $\Delta_{\text{band}} \propto \lambda^{1/3}$ minimizes transaction costs plus unhedged variance, trading delta **only** when $|\Delta_{\text{port}}| > \Delta_{\text{band}}$.
3. **25-Delta Skew & Butterfly Convexity Coupling with Perp Funding Carry:**
   - Call-skew squeezes ($\text{RR}_{25} \gg 0$) coincide with extreme positive perp funding ($f_t \gg 0$); put-panic crashes ($\text{RR}_{25} \ll 0$) coincide with deeply negative perp funding ($f_t \ll 0$).
   - Rather than blindly paying adverse perp funding on the delta-hedge leg, dynamically choosing between a **perpetual swap** (carrying annualized funding $f$) and a **dated quarterly future** (carrying annualized basis roll $b$) minimizes net delta-hedge carry drag while preserving full gamma harvesting (and stays in perp whenever funding is favorable to our hedge direction).

---

## 2. Clock Conventions, Venue Facts & Risk Envelope (`GROUND_TRUTH.md` §0–§4, §6)

- **Time zone:** Naive UTC everywhere. Annualization uses 24/7 crypto calendars: `DAYS_PER_YEAR = 365.0`, `HOURS_PER_YEAR = 8760.0`.
- **Clock domains never mixed (`GROUND_TRUTH.md §0.2, §6.1`):** Exchange event timestamps (`event_ms`) and local receipt timestamps (`recv_ms`) are checked separately; quotes with `recv_ms - event_ms > max_quote_age_ms` (default `30_000 ms`) or negative age emit `FLAT` with zero size.
- **Closed-bar causality:** Every realized-vol estimator, rolling z-score, funding lag, composite score, hedge band, instrument choice, and re-hedge trade at bar $t$ uses **strictly** observations $\le t$. Rolling z-score buffers at bar $t$ contain strictly prior valid observations $< t$ and are updated only after bar $t$ is emitted.
- **Funding sign & cross-venue clock comparison (`GROUND_TRUTH.md §1.1, §1.2`):**
  - Published funding rate sign: **a long pays `rate * notional` when positive; a short receives**.
  - Cross-venue rates are NEVER compared raw; every venue is annualized on its own settlement clock:
    $$f_{\text{ann}} = r_{\text{interval}} \cdot \frac{24}{\Delta h_{\text{interval}}} \cdot 365$$
    (Hyperliquid: $\Delta h = 1\text{h}$, floor $0.00125\%/\text{h} = 10.95\%/\text{yr}$, cap $4\%/\text{h}$; Deribit/Binance default: $\Delta h = 8\text{h}$).
- **Venue & cost realism (`GROUND_TRUTH.md §0.1, §1.1, §1.2`):**
  - Hyperliquid perp base tier: `4.5 bp` taker / `1.5 bp` maker (unverified in `apex/venue_profiles.py`), top-10 half-spread/slippage `2.0 bp` (`6.0 bp` outside top-10), `$10` minimum notional, 5-sig-fig ticks. Default conservative perp one-way friction: $\lambda_{\text{perp}} = (4.5 + 2.0) \times 10^{-4} = 6.5\text{ bp}$.
  - Dated quarterly future default conservative one-way friction: $\lambda_{\text{fut}} = (5.0 + 2.5) \times 10^{-4} = 7.5\text{ bp}$.
  - Deribit options: `order_path = none` in APEX; options fee schedule is explicitly **UNVERIFIED** (`GROUND_TRUTH.md §1.2`) and modeled conservatively as $\min(3.0\text{ bp}\cdot S,\; 12.5\%\cdot V_{\text{opt}}) + 3\%\cdot V_{\text{opt}}$ half-spread.
  - Intafaced exchange: lives in a separate repository; no APEX venue adapter exists yet (`GROUND_TRUTH.md §0.1`). Any Intafaced parameter references are offline research modeling only.
- **Risk limits (`GROUND_TRUTH.md §4`):**
  - Default maximum vol sleeve underlying notional is capped at `5%` of equity per asset (`max_vol_notional_frac = 0.05`, matching the `mainnet.py` 5% per-coin cap).
  - Uncapped short volatility is **forbidden** in signal output: `SHORT_VRP_CAPPED` ALWAYS enforces `wing_hedge_required = True` (both OTM crash put and OTM call cap wings).
  - Account-level hard stops (10% drawdown, 3% daily loss, `MARGIN_MAX = 0.80`, `HALT`/`FLATTEN`) remain enforced by the OMS/risk layer outside this pure signal/simulator module.

---

## 3. Formal Mathematical Specification

### 3.1 Exact Generalized Black-Scholes & Black-76 Pricing and Greeks

For spot/forward $S > 0$, strike $K > 0$, time to expiry $\tau \ge 0$ (years), implied volatility $\sigma > 0$, risk-free rate $r \in \mathbb{R}$, and cost-of-carry dividend/yield $q \in \mathbb{R}$:
- **Standard Black-Scholes:** $q = 0$, forward $F = S e^{r\tau}$.
- **Black-76 (options on forwards/futures):** $q = r$, input $S \equiv F$, both legs discounted by $D_r = e^{-r\tau}$.
- When $r = q = 0$ (standard crypto zero-rate pricing), Black-Scholes and Black-76 are algebraically identical.

Let $D_r = e^{-r\tau}$, $D_q = e^{-q\tau}$, and for $\tau > 0$ with $\sigma\sqrt{\tau} > 10^{-12}$:
$$d_1 = \frac{\ln(S/K) + (r - q + \tfrac{1}{2}\sigma^2)\tau}{\sigma\sqrt{\tau}}, \qquad d_2 = d_1 - \sigma\sqrt{\tau}$$

| Quantity | Call ($\text{is\_call} = \text{True}$) | Put ($\text{is\_call} = \text{False}$) | Units |
|---|---|---|---|
| Price $V$ | $S D_q \Phi(d_1) - K D_r \Phi(d_2)$ | $K D_r \Phi(-d_2) - S D_q \Phi(-d_1)$ | USD / coin |
| Delta $\Delta = \partial V / \partial S$ | $D_q \Phi(d_1)$ | $-D_q \Phi(-d_1)$ | coins / contract |
| Gamma $\Gamma = \partial^2 V / \partial S^2$ | $\dfrac{D_q \phi(d_1)}{S \sigma \sqrt{\tau}}$ | $\dfrac{D_q \phi(d_1)}{S \sigma \sqrt{\tau}}$ | $\text{coin}^2 / \text{USD}$ |
| Vega $\mathcal{V} = \partial V / \partial \sigma$ | $S D_q \phi(d_1) \sqrt{\tau}$ | $S D_q \phi(d_1) \sqrt{\tau}$ | USD per $+1.00$ vol |
| Theta $\Theta = -\partial V / \partial \tau$ | $-\dfrac{S D_q \phi(d_1)\sigma}{2\sqrt{\tau}} + q S D_q \Phi(d_1) - r K D_r \Phi(d_2)$ | $-\dfrac{S D_q \phi(d_1)\sigma}{2\sqrt{\tau}} - q S D_q \Phi(-d_1) + r K D_r \Phi(-d_2)$ | USD / year |
| Vanna $\partial^2 V / (\partial S \partial \sigma)$ | $-D_q \phi(d_1)\dfrac{d_2}{\sigma}$ | $-D_q \phi(d_1)\dfrac{d_2}{\sigma}$ | coins per $+1.00$ vol |
| Volga $\partial^2 V / \partial \sigma^2$ | $\mathcal{V}\dfrac{d_1 d_2}{\sigma}$ | $\mathcal{V}\dfrac{d_1 d_2}{\sigma}$ | USD per $(1.00\text{ vol})^2$ |

**Exact PDE & Put-Call Parity Invariants:**
$$V_C - V_P = S D_q - K D_r, \qquad \Theta + \frac{1}{2}\sigma^2 S^2 \Gamma + (r - q) S \Delta - r V = 0$$
In particular, when $r = q = 0$, $\Theta = -\frac{1}{2}\sigma^2 S^2 \Gamma$ holds identically for every strike and expiry.

**Zero-Expiry & Stability Guards:**
- When $\tau \le 10^{-12}$ or $\sigma\sqrt{\tau} \le 10^{-12}$, prices collapse continuously to intrinsic payoff $\max(0, S - K)$ / $\max(0, K - S)$, delta takes exact step limits ($\{1, 0.5, 0\}$ for calls; $\{-1, -0.5, 0\}$ for puts), and $\Gamma = \mathcal{V} = \Theta = \text{Vanna} = \text{Volga} = 0$.
- When $|d_1| > 40$, $\phi(d_1) = 0$ in IEEE-754 float64; diffusion Greeks ($\Gamma, \mathcal{V}, \text{Vanna}, \text{Volga}$) are set directly to $0.0$ to prevent `0.0 * inf = NaN`.

---

### 3.2 Realized Gamma-Scalping vs. Theta Carry Identity & Zero-Residual Discrete Decomposition

#### Continuous / Second-Order Taylor Attribution
For a delta-hedged option book ($h_{t-1} \approx -\Delta_{\text{opt}, t-1}$) under $r = q = 0$ with return $r_t = (S_t - S_{t-1})/S_{t-1}$, time step $\Delta t$, implied vol change $\Delta \sigma_t = \sigma_t - \sigma_{t-1}$, hedge funding/carry cost $\text{Funding}_t$, and rebalance cost $\text{Tcost}_t$:
$$\Delta \Pi_t \approx \frac{1}{2}\Gamma_{\text{port}} S_{t-1}^2 \left(r_t^2 - \sigma_{\text{imp}}^2 \Delta t\right) + \mathcal{V}_{\text{port}} \cdot \Delta \sigma_t - \text{Funding}_t - \text{Tcost}_t$$
where $\text{Funding}_t = h_{t-1} S_t f_{t,\text{bar}}$ (so $\text{funding\_pnl}_t = -\text{Funding}_t$).
- When realized variance exceeds implied variance ($\sum r_t^2 > \sum \sigma_{\text{imp}}^2 \Delta t$), long gamma ($\Gamma_{\text{port}} > 0$) generates positive gross gamma-scalping PnL.
- When realized variance falls below implied variance ($\sum r_t^2 < \sum \sigma_{\text{imp}}^2 \Delta t$), long gamma loses net theta decay, while capped short volatility ($\Gamma_{\text{port}} < 0$ near ATM) harvests positive variance risk premium.

#### Exact Zero-Residual Discrete-Time Sequential Repricing Attribution
In discrete time with finite price jumps $\Delta S_t$, finite vol shifts $\Delta \sigma_t$, and an intentional Whalley-Wilmott residual band delta $\Delta^{\text{res}}_{t-1} = \Delta_{\text{opt}, t-1} + h_{t-1}$, second-order Taylor approximations leave an unexplained higher-order residual. To achieve **exact accounting closure** at every bar $t$ across any multi-leg option portfolio $V_{\text{port}}(S, \sigma, \tau) = \sum_\ell q_\ell V_\ell(S, \sigma + \sigma_{\text{offset},\ell}, \tau)$, we evaluate exact sequential repricing along the path $(S_{t-1}, \sigma_{t-1}, \tau_{t-1}) \to (S_{t-1}, \sigma_{t-1}, \tau_t) \to (S_t, \sigma_{t-1}, \tau_t) \to (S_t, \sigma_t, \tau_t)$:

1. **Theta (Time Decay) PnL:**
   $$\text{theta\_pnl}_t = V_{\text{port}}(S_{t-1}, \sigma_{t-1}, \tau_t) - V_{\text{port}}(S_{t-1}, \sigma_{t-1}, \tau_{t-1})$$
2. **Gamma (Delta-Hedged Spot Convexity) PnL:**
   $$\text{gamma\_pnl}_t = \Big(V_{\text{port}}(S_t, \sigma_{t-1}, \tau_t) - V_{\text{port}}(S_{t-1}, \sigma_{t-1}, \tau_t)\Big) + h_{t-1}(S_t - S_{t-1})$$
   (decomposed diagnostically into $\frac{1}{2}\Gamma_{t-1}(\Delta S_t)^2 + \Delta^{\text{res}}_{t-1}\Delta S_t + R^{\text{ho}}_t$).
3. **Vega (Implied Volatility) PnL:**
   $$\text{vega\_pnl}_t = V_{\text{port}}(S_t, \sigma_t, \tau_t) - V_{\text{port}}(S_t, \sigma_{t-1}, \tau_t)$$
4. **Funding / Basis Carry PnL (on held delta hedge $h_{t-1}$):**
   $$\text{funding\_pnl}_t = -h_{t-1} S_t \cdot c_{t,\text{bar}}$$
   where $c_{t,\text{bar}} = f_{t,\text{ann}}\Delta t$ if hedged via `PERP`, or $b_{t,\text{ann}}\Delta t$ if hedged via `QUARTERLY_FUTURE`.
5. **Hedge Transaction Cost ($\ge 0$):**
   $$\text{hedge\_tcost\_usd}_t = \begin{cases} |h_t - h_{t-1}| S_t \lambda_{\text{active}} & \text{same instrument} \\ |h_{t-1}| S_t \lambda_{\text{prev}} + |h_t| S_t \lambda_{\text{new}} & \text{instrument switch} \end{cases}$$

**Exact Telescoping Closure Identity (Zero Residual at Every Step $t$ and Cumulative Total):**
$$\text{gamma\_pnl}_t + \text{theta\_pnl}_t + \text{vega\_pnl}_t + \text{funding\_pnl}_t - \text{hedge\_tcost\_usd}_t \equiv \Delta V_{\text{port}, t} + h_{t-1}\Delta S_t + \text{funding\_pnl}_t - \text{hedge\_tcost\_usd}_t \equiv \text{total\_pnl}_t$$
Upfront and roll option spreads/fees (`option_tcost_usd`) are tracked separately alongside `total_pnl_net_all_costs = total_pnl - option_tcost_usd` so both total economic PnL and the exact 5-term dynamic gamma-scalping identity remain transparent and exact to machine precision.

---

### 3.3 Exact Whalley-Wilmott / Zakamouline Asymptotic No-Trade Bandwidth

Under exponential CARA utility with absolute risk aversion $\gamma_{\text{risk}} > 0$ ($\text{USD}^{-1}$, related to relative risk aversion $A_{\text{rel}}$ and equity $W_0$ by $\gamma_{\text{risk}} = A_{\text{rel}} / W_0$) and one-way proportional transaction cost $\lambda \ge 0$ (fee + half-spread fraction), Whalley & Wilmott (1997) derive the optimal asymptotic delta no-trade half-bandwidth:
$$\Delta_{\text{band}} = \left(\frac{3}{2} \frac{e^{-r\tau} \lambda S \Gamma_{\text{port}}^2}{\gamma_{\text{risk}}}\right)^{1/3}$$

**Dimensional Check:**
$$\left[\frac{S \cdot \Gamma_{\text{port}}^2}{\gamma_{\text{risk}}}\right] = \frac{(\text{USD}/\text{coin}) \cdot (\text{coin}^2/\text{USD})^2}{\text{USD}^{-1}} = \text{coin}^3 \implies [\Delta_{\text{band}}] = \text{coins}$$
- **Exact Scaling Laws:** $\Delta_{\text{band}} \propto \lambda^{1/3}$, $|\Gamma_{\text{port}}|^{2/3}$, $S^{1/3}$, $\gamma_{\text{risk}}^{-1/3}$. When $\lambda = 0$ or $\Gamma_{\text{port}} = 0$, $\Delta_{\text{band}} = 0$.
- **Zakamouline (2006) Linear Refinement (Diagnostic):** For finite horizon $\tau > 0$ and implied vol $\sigma > 0$, Zakamouline adds linear offset $H_0 = \frac{\lambda}{\gamma_{\text{risk}} S \sigma^2 \tau}$ giving $\Delta_{\text{band}}^{\text{Zak}} = \Delta_{\text{band}} + H_0$.
- **Singular Control Reflecting Barrier:** At bar $t$, let $\Delta_{\text{port}, t} = \Delta_{\text{opt}, t} + h_{t-1}$:
  - If $|\Delta_{\text{port}, t}| \le \Delta_{\text{band}, t}$: **no trade** ($h_t = h_{t-1}$, zero transaction cost).
  - If $\Delta_{\text{port}, t} > \Delta_{\text{band}, t}$: trade $\Delta h_t = -(\Delta_{\text{port}, t} - \Delta_{\text{band}, t})$ (reflect to $+\Delta_{\text{band}, t}$).
  - If $\Delta_{\text{port}, t} < -\Delta_{\text{band}, t}$: trade $\Delta h_t = -(\Delta_{\text{port}, t} + \Delta_{\text{band}, t})$ (reflect to $-\Delta_{\text{band}, t}$).

---

### 3.4 Perp Funding-Convexity Coupling & Optimal Delta-Hedge Instrument Selection

Let the desired signed hedge position be $h \in \mathbb{R}$ coins ($s_h = \operatorname{sign}(h) \in \{-1, 0, +1\}$), annualized perp funding be $f_{\text{ann}}$ (positive when longs pay shorts), and annualized dated quarterly future basis roll be $b_{\text{ann}} = \frac{F/S - 1}{\tau_{\text{fut}}}$ (positive in contango where $F > S$):

- **Annualized Carry Cost:**
  $$C^{\text{carry}}_{\text{perp}} = s_h \cdot f_{\text{ann}}, \qquad C^{\text{carry}}_{\text{fut}} = s_h \cdot b_{\text{ann}}$$
  - *Call-skew squeeze ($f_{\text{ann}} \gg b_{\text{ann}} > 0$):* Long delta hedge ($s_h = +1$) avoids steep positive perp funding by switching to `QUARTERLY_FUTURE`; short delta hedge ($s_h = -1$) stays in `PERP` to harvest elevated positive funding carry.
  - *Put-panic crash ($f_{\text{ann}} \ll b_{\text{ann}}$, $f_{\text{ann}} < 0$):* Short delta hedge ($s_h = -1$) avoids paying steep negative perp funding by switching to `QUARTERLY_FUTURE`; long delta hedge ($s_h = +1$) stays in `PERP` to receive negative funding carry.
- **Amortized Execution & Hysteresis Switching Cost:** Over expected holding horizon $T_{\text{hold}} = \text{expected\_hold\_days} / 365$:
  - Fresh position: $C^{\text{exec}}_j = 2 \lambda_j / T_{\text{hold}}$.
  - Existing position in instrument $k$: keeping $k$ has $0$ switching friction; switching to $j \ne k$ incurs $(\lambda_k + \lambda_j) / T_{\text{hold}} + \text{switch\_buffer\_ann}$ (default `0.5%/yr`) so marginal carry noise never triggers fee-bleeding churn.
- Select $j^* = \arg\min_{j \in \{\text{PERP}, \text{QUARTERLY\_FUTURE}\}} (C^{\text{carry}}_j + C^{\text{exec}}_j)$ (or `"NONE"` if $|h| \le 10^{-12}$).

---

### 3.5 Causal 25-Delta Skew, Butterfly Convexity & Composite Signal (`score_vol_skew_and_carry_signal_causal`)

At each bar $t$, using strictly information $\le t$:
1. **Volatility Risk Premium:** $\text{vrp\_vol}_t = \sigma^{\text{imp}}_t - \hat{\sigma}^{\text{RV}}_t$, $\text{vrp\_var}_t = (\sigma^{\text{imp}}_t)^2 - (\hat{\sigma}^{\text{RV}}_t)^2$, where $\hat{\sigma}^{\text{RV}}_t$ is either provided causally or estimated from trailing `rv_window` log returns of `spot[0..t]`.
2. **25-Delta Skew & Butterfly Convexity:**
   $$\text{RR}_{25, t} = \sigma_{25C, t} - \sigma_{25P, t}, \qquad \text{BF}_{25, t} = \frac{1}{2}(\sigma_{25C, t} + \sigma_{25P, t}) - \sigma_{\text{ATM}, t}$$
   Causal rolling z-scores `rr25_z`, `bf25_z`, `funding_z`, `vrp_z` are computed strictly against the prior trailing buffer (`< t`, sample `ddof=1`).
3. **Funding-Skew Coupling:**
   $$c_{\text{fund}, t} = \tanh\!\left(\frac{\max(0, |f_{\text{ann}, t}| - f_{\text{calm}})}{f_{\text{scale}}}\right) \ge 0$$
   $$\text{skew\_funding\_coupling}_t = \operatorname{sign}(\text{RR}_{25,t}) \cdot \operatorname{sign}(f_{\text{ann},t}) \cdot \tanh\!\left(\frac{\min(|\text{rr25\_z}_t|, |\text{funding\_z}_t|)}{2}\right)$$
   Positive coupling flags aligned call-skew/positive-funding squeezes or put-panic/negative-funding cascades.
4. **Composite Score $\in [-1, +1]$** (`+` = long gamma, `-` = short VRP):
   $$S^{\text{comp}}_t = \operatorname{clip}\!\left(-0.55\tanh\!\left(\frac{\text{vrp\_vol}_t}{0.12}\right) - 0.15\tanh\!\left(\frac{\text{bf25\_z}_t}{2}\right) + 0.20\,c_{\text{fund}, t} - 0.10\tanh\!\left(\frac{\text{term\_slope}_t}{0.08}\right),\; -1,\; 1\right)$$
5. **Target Exposure & Mandatory Wing Rule:**
   - **`LONG_GAMMA`:** triggered when $\text{vrp\_vol}_t \le -0.02$, or $S^{\text{comp}}_t \ge 0.20$, or acute funding stress ($|f_{\text{ann}, t}| \ge 0.50$ with $\text{vrp\_vol}_t \le 0.02$). `wing_hedge_required = False`.
   - **`SHORT_VRP_CAPPED`:** triggered ONLY when $\text{vrp\_vol}_t \ge 0.04$, $S^{\text{comp}}_t \le -0.20$, $|f_{\text{ann}, t}| < 0.50$, not in term backwardation ($\text{term\_slope}_t \ge -0.02$), and no extreme skew panic ($|\text{rr25\_z}_t| < 2.25$). **`wing_hedge_required = True` ALWAYS** (15-delta crash put wing at `1.25x–1.50x` + 15-delta upside call wing at `1.00x`).
   - **`FLAT`:** neutral intermediate state or stale quote (`is_stale = True`).
   - Sizing is strictly bounded by `target_notional_usd <= equity_usd * max_vol_notional_frac` (default 5% of equity).

---

## 4. Honest Failure Modes

1. **Discrete Gap & Liquidation Cascade Risk:** Delta hedging at discrete hourly/daily intervals cannot fill continuously through a sudden $\pm 20\%$ gap. On `SHORT_VRP_CAPPED`, although OTM wings cap ultimate expiry loss, mark-to-market vega expansion and widening option bid-ask spreads can still inflict sharp intraday drawdowns.
2. **Pin Risk Near Expiry:** As $\tau \to 0$ with $S \approx K$, ATM $\Gamma \to \infty$ and $\Delta$ approaches a step discontinuity. Holding ATM options inside `< 2 DTE` causes unstable Whalley-Wilmott bands and extreme hedge slippage (`auto_roll` at `roll_dte_days >= 2.0` is mandatory in multi-week deployment).
3. **Deribit Inverse Coin-Margin Convexity (`GROUND_TRUTH.md §1.2`):** Standard Deribit BTC/ETH options are coin-margined (`coin_delta = bs_delta - coin_price`), which amplifies short-put margin exhaustion during severe crashes. Production deployment must use USDC-margined linear options or apply an explicit coin-margin delta adjustment and $2\times$ collateral haircut.
4. **Cross-Venue Margin & Transfer Latency:** Holding options on Deribit while delta-hedging perps on Hyperliquid introduces split-margin liquidation risk during fast trends because unrealized gains on one venue cannot instantly top up maintenance margin on the other.
5. **Quarterly Future Basis Blowouts & Roll Illiquidity:** Dated quarterly futures can suffer wider spreads and temporary basis dislocations during squeezes; switching legs pays double spread + fee (`lambda_perp + lambda_fut`), which erodes savings if funding regimes mean-revert faster than `expected_hold_days`.
6. **Unpriced Venue Tail Risks (`GROUND_TRUTH.md §1.1`):** Auto-deleveraging (ADL), oracle-vs-mark divergence, venue rate limits, and options liquidity evaporation during panics are not captured in offline synthetic simulations.

---

## 5. Pre-Registration Controls, Validation Protocol & Kill Criteria (`GROUND_TRUTH.md` §5)

- **Data Splits & Single-Use Holdout Discipline:**
  - Requires verified historical crypto options surface + perp/future funding/basis dataset before any real-data backtest.
  - Pre-registered split: Development `2021-01-01` to `2024-06-30`; locked single-use Holdout `2024-07-01` to `2026-09-30` (opened at most once via `apex.validation.holdout.open_once` strictly after all development gates pass).
- **Mandatory Controls:**
  1. Bit-for-bit lookahead shuffling invariance (`GROUND_TRUTH.md §6.5`) on both causal signal generator and causal path simulator.
  2. Shuffled-label null control ($\ge 50$ deterministic permutations yielding mean IC/Sharpe indistinguishable from zero).
  3. Ablation controls: (a) Whalley-Wilmott band vs. naive bar-by-bar hedging ($\Delta_{\text{band}} = 0$); (b) dynamic perp-vs-future hedge selector vs. static perp-only hedge; (c) capped short VRP vs. uncapped short straddle during crash episodes.
- **Pass Bar (`PORTFOLIO_GATES`, `GROUND_TRUTH.md §5`):**
  - Development: Net Sharpe (365d) $> 0.75$, Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ at live firm `REGISTRY_TRIALS` (`FIRM_SR_SD = 0.91`), bootstrap 95th-percentile max drawdown $< 25\%$, $\ge 100$ trades, positive net Sharpe at `2x` execution costs and `1-bar-late` execution, shuffled-label control mean $\le 0$.
  - Holdout survival: Net Sharpe $> 0.50$, positive at `2x` costs and `1-bar-late`, max drawdown $< 25\%$.
- **Immediate Kill Criteria (retire without post-hoc tuning):**
  1. Any violation of zero-residual PnL attribution or lookahead invariance.
  2. Net Sharpe $\le 0$ at `2x` execution costs or `1-bar-late` execution on development.
  3. Whalley-Wilmott band fails to reduce cumulative hedge cost relative to bar-by-bar hedging at realistic Hyperliquid/Deribit friction.
  4. Holdout failure (logged honestly as `FAILS HOLDOUT`).
- **Registration & Capital Boundary:** Upon main-agent merge into `docs/HL_EDGE.md`, counts as 1 trial cluster (`gamma_scalp_funding_arb`). Passing all gates earns **only** a forward paper shadow run — never live capital, order routing, or limit changes without explicit owner authorization.
