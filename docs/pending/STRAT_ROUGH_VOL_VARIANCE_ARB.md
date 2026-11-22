# Pre-Registration & Mathematical Specification: `rough_vol_variance_arb` — Diamond #14: Rough-Volatility Hurst Exponent, Carr-Madan Model-Free Variance-Swap Replication & Skew Term-Structure Arbitrage Engine

> **Status:** DRAFT pre-registration & formal math specification in `docs/pending/STRAT_ROUGH_VOL_VARIANCE_ARB.md`. **Not yet registered in `docs/HL_EDGE.md`; firm trial count in `apex/trials.py` unchanged.** Pure offline deterministic engine (`stdlib + numpy + scipy` only): zero network calls, zero disk I/O, zero RNG, zero signing or exchange credentials, zero live order paths. Per `docs/GROUND_TRUTH.md` §5, this draft must be reviewed and merged by the main agent before running any historical or forward research trials, and passing offline tests does **not** authorize live capital or options execution.

- **Implementation:** [`apex/strategies/rough_vol_variance_arb.py`](../../apex/strategies/rough_vol_variance_arb.py)
- **Verification Suite:** [`tests/test_rough_vol_variance_arb.py`](../../tests/test_rough_vol_variance_arb.py)

---

## 1. Executive Hypothesis & Economic Mechanism

Standard Markovian stochastic volatility models (Heston, SABR, local-vol diffusions) assume log-volatility behaves like a standard Brownian motion with Hurst exponent $H = 0.50$, predicting that the ATM implied-volatility skew flattens to a finite constant as time to expiry $T \to 0$. Empirical high-frequency crypto and equity volatility violates this assumption severely (Gatheral, Jaisson & Rosenbaum 2018; Bayer, Friz & Gatheral 2016): log realized volatility exhibits **rough** anti-persistent fractional scaling with $H \in (0.05, 0.25) \ll 0.50$, which forces the equilibrium ATM implied-volatility skew to follow a power-law explosion $\psi(T) \propto T^{H - 0.5}$ as $T \to 0$.

This creates three tightly coupled, quantifiable edges in crypto options markets (Deribit / OKX / Bybit):

1. **Causal Rough-Volatility Hurst & RFSV Variance Forecasting:**
   Estimating the realized Hurst exponent $\hat{H}_t$ strictly causally from trailing log-volatility variograms identifies whether the volatility process is currently rough ($\hat{H}_t < 0.40$), Brownian ($\hat{H}_t \in [0.40, 0.60]$), or persistent ($\hat{H}_t > 0.60$), and produces a closed-form power-law-kernel RFSV conditional realized variance forecast $\widehat{\sigma^2}_{t+\Delta \mid t}$ that accounts for rapid rough mean-reversion rather than naive Markovian persistence.
2. **Model-Free Variance Risk Premium (VRP) via Exact Carr-Madan Static Replication:**
   Comparing the model-free fair variance-swap volatility $\sigma_{\text{var}}(T)$ — replicated statically from listed OTM puts and calls with exact weights $w_i = \frac{2 e^{rT}}{T}\frac{\Delta K_i}{K_i^2}$ — against the causal RFSV realized-volatility forecast isolates genuine variance risk premium net of full bid-ask strip replication width, venue option fees, strike-spacing / wing-truncation discretization bounds, and mandatory crash-wing variance caps.
3. **Rough-Vol ATM Skew Term-Structure Calendar Arbitrage:**
   During localized liquidation waves, gamma squeezes, or retail event hedging, short-dated (`1d–7d`) skew frequently overshoots or undershoots the rough-vol power-law fair value $\psi(T) = c \cdot T^{H - 0.5}$ relative to monthly (`30d–90d`) tenors. Sizing a $c$-neutral calendar risk-reversal spread with exact rough-vol hedge ratio $h = (T_f / T_b)^{H - 0.5}$ isolates pure tenor convexity dislocation net of both legs' bid-ask spreads, paired with mandatory deep-OTM crash-put wing protection whenever front put skew is sold.

---

## 2. Units, Calendar, Sign Conventions & Clock Domains (`GROUND_TRUTH.md` §0, §2, §6)

| Quantity | Unit | Convention |
|---|---|---|
| Time to expiry (`time_to_expiry_yr`, $T$) | Years | 24/7 crypto calendar: $T = \text{tte\_days} / 365.0$ (`GROUND_TRUTH.md` §1.2, §5). |
| Forward ($F$), Strike ($K$) | USD per coin | Strictly positive finite floats ($F, K > 0$). |
| Option prices (`bid`, `ask`, `mid`) | USD per 1-coin contract | Finite, $0 \le \text{bid} \le \text{mid} \le \text{ask}$. |
| Log-moneyness ($k$) | Dimensionless | $k = \ln(K / F)$. OTM puts: $k < 0$; OTM calls: $k > 0$; ATM forward: $k = 0$. |
| Volatility ($\sigma$, `fair_vol_ann`, `rv`) | $\text{yr}^{-1/2}$ | Annualized decimal (`0.60` = 60% vol = 60 vol points). |
| Volatility points (`*_vol_pts`) | Percentage points | $1\text{ vol pt} = 0.01$ annualized decimal volatility ($100\text{ bp}$ of IV). |
| Annualized variance ($\sigma^2$) | $\text{yr}^{-1}$ | Square of annualized decimal volatility (`0.36` for 60% vol). |
| ATM skew magnitude ($\psi(T)$) | $\text{yr}^{-1/2}$ per unit $k$ | $\psi(T) = \left|\frac{\partial \sigma_{\text{BS}}(k, T)}{\partial k}\right|_{k=0} \ge 0$. |
| Risk-free / carry rate ($r$) | $\text{yr}^{-1}$ | Continuously compounded annualized rate (default `0.0`). |
| Timestamps & Clock Domains | Naive UTC / epoch ms | `event_ms` (exchange quote timestamp) and `recv_ms` (local arrival timestamp) are kept strictly separate and never mixed (`GROUND_TRUTH.md` §0.2, §6.1). Snapshots with `recv_ms - event_ms > max_quote_age_ms` (default `30_000 ms`) or negative age are rejected as `STALE`. |
| Closed-Bar Causality | Bar index $t$ | All Hurst estimates, RFSV forecasts, Carr-Madan fair variance strikes, skew fits, and trade positions at bar $t$ depend **exclusively** on observations $\le t$. Position $u_{t-1}$ decided at bar $t-1$ close settles against bar $t$'s realized variance. |

---

## 3. Mathematical Specification

### 3.1 Gatheral-Jaisson-Rosenbaum (2018) Causal Rough-Volatility Hurst Estimator

Given a strictly causal trailing sequence of positive realized volatilities $\{\sigma_0, \sigma_1, \dots, \sigma_t\}$ (all observed at or before cutoff $t$), define log-volatility $X_s = \ln \sigma_s$. Under the Rough Fractional Stochastic Volatility (RFSV) model:

$$X_{s+\Delta} - X_s = \nu \left(W_{s+\Delta}^H - W_s^H\right), \qquad H \in (0, 1),\; \nu > 0$$

where $W^H$ is a fractional Brownian motion with Hurst exponent $H$. For each integer lag $\Delta \in \mathcal{L}$ (default $\mathcal{L} = (1, 2, 4, 8, 16)$ filtered strictly to lags with $N_\Delta = L - \Delta \ge 2$) and each moment order $q \in \mathcal{Q}$ (default $\mathcal{Q} = (1.0, 2.0)$), compute the sample $q$-th order log-volatility variogram (structure function):

$$m(q, \Delta) = \frac{1}{L - \Delta} \sum_{s=\Delta}^{L-1} \left|\ln \sigma_s - \ln \sigma_{s-\Delta}\right|^q$$

Under monofractal fBm scaling:

$$\mathbb{E}\!\left[|X_{s+\Delta} - X_s|^q\right] = C_q \, \nu^q \, \Delta^{q H}, \qquad C_q = \mathbb{E}[|Z|^q] = \frac{2^{q/2} \Gamma\!\left(\frac{q+1}{2}\right)}{\sqrt{\pi}}$$

Taking natural logarithms yields a linear scaling relation for each $q \in \mathcal{Q}$:

$$\ln m(q, \Delta) = a_q + \zeta_q \ln \Delta + \epsilon_{q,\Delta}, \qquad \zeta_q = q H, \qquad a_q = \ln C_q + q \ln \nu$$

1. **Per-$q$ OLS Regression:** Regressing $y_{q,k} = \ln m(q, \Delta_k)$ on $x_k = \ln \Delta_k$ yields slope $\hat{\zeta}_q$, intercept $\hat{a}_q$, implied Hurst $\hat{H}_q = \hat{\zeta}_q / q$, goodness-of-fit $R_q^2 = \operatorname{clip}(1 - \text{SSE}_q / \text{SST}_q, 0, 1)$, and vol-of-vol estimate $\hat{\nu}_q = \left(\exp(\hat{a}_q) / C_q\right)^{1/q}$.
2. **Aggregated Causal Estimates:**
   $$\hat{H}_{\text{raw}} = \frac{1}{|\mathcal{Q}|}\sum_{q \in \mathcal{Q}} \hat{H}_q, \qquad \hat{H} = \operatorname{clip}(\hat{H}_{\text{raw}},\, 0.01,\, 0.99), \qquad R^2 = \frac{1}{|\mathcal{Q}|}\sum_{q \in \mathcal{Q}} R_q^2$$
3. **Regime Classification:**
   - **`ROUGH`**: $\hat{H} < 0.40$ (anti-persistent rough volatility; typical crypto/equity $H \in [0.05, 0.25]$).
   - **`BROWNIAN`**: $0.40 \le \hat{H} \le 0.60$ (standard Markovian diffusion $H \approx 0.50$).
   - **`PERSISTENT`**: $\hat{H} > 0.60$ (long-memory trending volatility).
4. **Closed-Form Causal RFSV Conditional Realized-Volatility Forecast (Gatheral-Jaisson-Rosenbaum 2018, §5.1):**
   For rough volatility ($H < 0.5$) at forecast horizon $\Delta \ge 1$ using trailing causal lags $j = 0, 1, \dots, M-1$:
   $$w_0 = \frac{0.5^{0.5 - H}}{\Delta (0.5 - H)}, \qquad w_j = \frac{1}{(j + \Delta)\, j^{H + 0.5}} \quad (j \ge 1), \qquad \tilde{w}_j = \frac{w_j}{\sum_{k=0}^{M-1} w_k}$$
   $$\widehat{\log \sigma}_{t+\Delta \mid t} = \sum_{j=0}^{M-1} \tilde{w}_j \ln \sigma_{t-j}$$
   Note that as $H \to 0.5^-$, $w_0 \to +\infty$ and $\tilde{w}_0 \to 1$, recovering the exact Brownian martingale predictor $\widehat{\log \sigma}_{t+\Delta \mid t} = \ln \sigma_t$ continuously (for $H \ge 0.5$, $\tilde{w}_0 = 1$). With bounded conditional log-vol forecast variance $s_{\Delta}^2 = \min\!\left(0.25,\; c_{\text{RFSV}}(H)\, \hat{\nu}^2 \Delta^{2H}\right)$ where $c_{\text{RFSV}}(H) = \frac{\Gamma(3/2 - H)}{\Gamma(H + 1/2)\Gamma(2 - 2H)}$ for $H < 0.5$ and $1.0$ otherwise:
   $$\widehat{\sigma^2}_{t+\Delta \mid t} = \exp\!\left(2 \widehat{\log \sigma}_{t+\Delta \mid t} + 2 s_{\Delta}^2\right), \qquad \hat{\sigma}^{\text{RFSV}}_{t+\Delta \mid t} = \sqrt{\widehat{\sigma^2}_{t+\Delta \mid t}}$$

---

### 3.2 Carr-Madan (1998) Model-Free Fair Variance-Swap Strike & Replication Bounds

For a single expiry $T > 0$ (in years), forward $F > 0$, rate $r$, and sorted unique OTM strikes $0 < K_0^{\text{grid}} < K_1^{\text{grid}} < \dots < K_{M-1}^{\text{grid}}$:

1. **ATM Cutoff $K_0$ & OTM Quote Selection:**
   Let $K_0 = \max\{K_i : K_i \le F\}$ (or $K_{\min}$ if all strikes exceed $F$, triggering a truncation warning).
   - For $K_i < K_0$: select OTM Put quote $Q(K_i) = P(K_i)$.
   - For $K_i > K_0$: select OTM Call quote $Q(K_i) = C(K_i)$.
   - For $K_i = K_0$: if both Put and Call are quoted, $Q(K_0) = \frac{1}{2}(P(K_0) + C(K_0))$; otherwise use the available quote at $K_0$.
2. **Exact Strike Spacing $\Delta K_i$ and Static Replication Weights $w_i$:**
   $$\Delta K_i = \begin{cases} K_1 - K_0^{\text{grid}}, & i = 0 \\ \frac{1}{2}(K_{i+1} - K_{i-1}), & 0 < i < M - 1 \\ K_{M-1}^{\text{grid}} - K_{M-2}^{\text{grid}}, & i = M - 1 \end{cases}, \qquad w_i = \frac{2 e^{rT}}{T}\frac{\Delta K_i}{K_i^2}$$
3. **Model-Free Fair Variance-Swap Strike:**
   $$\sigma_{\text{var}}^2(T) = \max\!\left(0,\; \sum_{i=0}^{M-1} w_i \, Q_{\text{mid}}(K_i) - \frac{1}{T}\left(\frac{F}{K_0} - 1\right)^2\right), \qquad K_{\text{var}} = \sigma_{\text{var}}(T) = \sqrt{\sigma_{\text{var}}^2(T)}$$
4. **Realistic Bid/Ask Replication Width Including Venue Option Fees (`GROUND_TRUTH.md` §1.2, §6.2):**
   Never assume mid fills. For each OTM option contract on venue $v \in \{\text{deribit}, \text{okx}, \text{bybit}\}$ (note: per `GROUND_TRUTH.md` §1.2, all crypto options fee schedules are **UNVERIFIED** base-tier approximations and must be confirmed before live use):
   - Deribit: `fee_under_bp = 3.0 bp` of forward notional, capped at `12.5%` of option premium.
   - OKX / Bybit: `fee_under_bp = 3.0 bp` of forward notional, capped at `7.0%` of option premium.
   $$f_i(q) = \min\!\left(\text{fee\_under\_bp} \cdot 10^{-4} \cdot F,\; \text{fee\_prem\_cap} \cdot q\right)$$
   - **Buy-strip (Ask) replication:** $Q_i^{\text{ask, all-in}} = Q_i^{\text{ask}} + f_i(Q_i^{\text{ask}})$ $\implies$ $\text{ask\_vol\_ann}$.
   - **Sell-strip (Bid) replication:** $Q_i^{\text{bid, all-in}} = \max(0,\, Q_i^{\text{bid}} - f_i(Q_i^{\text{bid}}))$ $\implies$ $\text{bid\_vol\_ann}$.
   - **Round-trip replication width (vol points):**
     $$\text{replication\_spread\_vol\_pts} = (\text{ask\_vol\_ann} - \text{bid\_vol\_ann}) \times 100$$
5. **Exact Wing-Truncation & Strike-Spacing Discretization Error Bounds:**
   - **Wing-Truncation Bound (exact log-contract Black-76 tail integrals):**
     Let $k_L = \ln(K_{\min}/F) < 0$ with wing vol $\sigma_L$ (boundary quote IV if supplied, else $\sigma_{\text{var}}$), and $k_R = \ln(K_{\max}/F) > 0$ with wing vol $\sigma_R$. Using Black-76 $d_{1,w} = \frac{-k_w + \frac{1}{2}\sigma_w^2 T}{\sigma_w \sqrt{T}}$ and $d_{2,w} = d_{1,w} - \sigma_w\sqrt{T}$:
     $$\varepsilon_{\text{left}} = \frac{2}{T}\left[\frac{F}{K_{\min}}\Phi(-d_{1,L}) + \left(k_L + \frac{1}{2}\sigma_L^2 T - 1\right)\Phi(-d_{2,L}) + \sigma_L\sqrt{T}\,\phi(d_{2,L})\right]$$
     $$\varepsilon_{\text{right}} = \frac{2}{T}\left[\frac{F}{K_{\max}}\Phi(d_{1,R}) + \left(k_R + \frac{1}{2}\sigma_R^2 T - 1\right)\Phi(d_{2,R}) - \sigma_R\sqrt{T}\,\phi(d_{2,R})\right]$$
     (Notice $\varepsilon_{\text{left}}(F) + \varepsilon_{\text{right}}(F) \equiv \sigma^2$ identically!)
     Total wing-truncation vol impact:
     $$\Delta\sigma_{\text{trunc, pts}} = \left(\sqrt{\sigma_{\text{var}}^2 + \varepsilon_{\text{left}} + \varepsilon_{\text{right}}} - \sigma_{\text{var}}\right) \times 100$$
     `wing_truncation_warning = True` whenever left or right wing coverage falls below $2.5\,\sigma_{\text{var}}\sqrt{T}$, either side of $F$ is missing, fewer than 5 strikes are supplied, or $\Delta\sigma_{\text{trunc, pts}} > 0.50$ vol pts.
   - **Strike-Spacing Discretization Bound:**
     Combining the ATM slope-jump kink error across $K_0$ and the composite trapezoidal Euler-Maclaurin second-difference bound over smooth interior intervals for $h(K) = \frac{2 e^{rT}}{T}\frac{Q(K)}{K^2}$:
     $$\varepsilon_{\text{spacing}} = \frac{1}{4 T}\left(\frac{\Delta K_{\text{ATM}}}{K_0}\right)^2 + \sum_{i \text{ away from } K_0} \frac{(K_{i+1} - K_i)^3}{12}\left|\frac{h_{i+1} - 2 h_i + h_{i-1}}{\Delta K_i^2}\right|$$

---

### 3.3 Rough-Vol ATM Skew Term-Structure Law & Hedged Calendar Arbitrage

Under rough volatility with causal Hurst exponent $H \in (0, 0.5)$, the theoretical ATM implied-volatility skew scales across expiry $T$ as:

$$\psi(T) = \left|\frac{\partial \sigma_{\text{BS}}(k, T)}{\partial k}\right|_{k=0} \approx c \cdot T^{H - 0.5}$$

Given observed expiries $\{(T_j, \psi_j, s_j)\}_{j=1}^M$ sorted by $0 < T_1 < \dots < T_M$ (where $s_j \ge 0$ is the full bid-ask execution spread in skew units at tenor $j$):

1. **Outlier-Resistant Fair Scale Fit:**
   Each tenor implies scale constant $c_j = \psi_j \cdot T_j^{0.5 - H}$. Using the geometric median $\hat{c} = \exp(\operatorname{median}_j \ln c_j)$ ensures that a single dislocated front expiry (e.g., an event-spiked 3-day skew) cannot contaminate the fair power-law baseline $\hat{\psi}_j = \hat{c} \cdot T_j^{H - 0.5}$.
2. **Exact $c$-Neutral Calendar Skew Hedge Ratio:**
   For any front/back pair $T_f < T_b$, shorting $1$ unit of front skew and buying $h$ units of back skew with
   $$h = \left(\frac{T_f}{T_b}\right)^{H - 0.5} = \left(\frac{T_b}{T_f}\right)^{0.5 - H}$$
   is **identically invariant to parallel shifts in the power-law level $c$**:
   $$\text{Gross Edge} = (\psi_f - \hat{c} T_f^{H - 0.5}) - h(\psi_b - \hat{c} T_b^{H - 0.5}) \equiv \psi_f - h \psi_b$$
3. **Spread-Gated Signal & Mandatory Crash-Wing Protection:**
   The conservative round-trip replication cost across both legs is $\text{Cost}_{f,b} = s_f + h \cdot s_b$.
   $$\text{Net Edge}_{f,b} = \max\!\left(0,\; |\psi_f - h \psi_b| - \text{Cost}_{f,b}\right)$$
   Selecting the pair maximizing risk-normalized net edge $\text{Net Edge}_{f,b} / (1 + h)$:
   - If $\text{Net Edge} > \text{min\_net\_edge}$, relative dislocation clears `min_rel_dislocation`, and (for $M \ge 3$ tenors) robust cross-tenor log-residual z-score clears $|z| \ge \text{min\_dislocation\_zscore}$ (default `2.0`, preventing false triggers from finite-sample Hurst estimation drift across smooth power-law curves):
     - $\psi_f - h \psi_b > 0 \implies$ **`SELL_FRONT_BUY_BACK_SKEW`** (short front skew, long $h\times$ back skew, **PLUS mandatory deep-OTM front crash-put wing cap** to eliminate unbounded left-tail jump gamma).
     - $\psi_f - h \psi_b < 0 \implies$ **`BUY_FRONT_SELL_BACK_SKEW`** (long front skew, short $h\times$ back skew).
   - Otherwise $\implies$ **`FLAT`**.

---

### 3.4 Causal Variance-Swap Replay & Risk Envelope (`simulate_variance_arb_stream_causal`)

At each chronological bar $t$:

1. **Settlement of Held Position $u_{t-1}$ (Zero Lookahead):**
   Given previous position $u_{t-1} \in [-1, +1]$ entered at bar $t-1$ with vega notional $N_{\text{vega}, t-1}$ and variance notional $N_{\text{var}, t-1} = \frac{50\, N_{\text{vega}, t-1}}{K_{\text{var}, t-1}}$:
   - Realized variance observed at bar $t$ is $V^{\text{real}}_t = (\sigma^{\text{RV}}_t)^2$.
   - **Mandatory Tail Cap (`var_cap_multiplier = 2.5`):** For short variance ($u_{t-1} < 0$), settled realized variance is capped at $V^{\text{capped}}_t = \min(V^{\text{real}}_t,\, (m_{\text{cap}} K_{\text{var}, t-1})^2)$, funded by deducting `wing_cap_cost_vol` from the effective short strike $K^{\text{eff, short}}_{t-1} = \max(0, \text{bid\_vol}_{t-1} - c_{\text{cap}})$.
   - **Long variance** enters at $K^{\text{eff, long}}_{t-1} = \text{ask\_vol}_{t-1}$ (full ask spread + fees).
   - **Gross vs. Net PnL Decomposition:**
     $$\text{Gross PnL}_t = u_{t-1} \cdot N_{\text{var}, t-1} \cdot \left(V^{\text{real}}_t - K_{\text{var}, t-1}^2\right) \cdot \phi_{\text{dt}}$$
     $$\text{Net PnL}_t = u_{t-1} \cdot N_{\text{var}, t-1} \cdot \left(V^{\text{settled}}_t - (K^{\text{eff}}_{t-1})^2\right) \cdot \phi_{\text{dt}} + \text{SkewArbPnL}_t$$
     where $\phi_{\text{dt}} \in (0, 1]$ is the holding-period fraction.
2. **Causal Decision at Bar $t$ (Data $\le t$ Only):**
   - Check clock freshness (`recv_ms - event_ms <= max_quote_age_ms`) and drawdown halt (`dd_t <= max_drawdown_halt = 10%`, matching `GROUND_TRUTH.md` §4).
   - Replicate current strip via `compute_carr_madan_variance_swap`.
   - Update trailing `rv_history` with $\sigma^{\text{RV}}_t$, estimate causal $\hat{H}_t$ via `estimate_hurst_exponent_causal`, and compute causal RFSV forecast $\hat{\sigma}^{\text{RFSV}}_t$.
   - Short-VRP net edge: $e_{\text{short}} = (\text{bid\_vol}_t - c_{\text{cap}}) - \hat{\sigma}^{\text{RFSV}}_t$. Blocked whenever `wing_truncation_warning` is True, realized-vol crash ratio exceeds threshold, or drawdown halt is tripped.
   - Long-VRP net edge: $e_{\text{long}} = \hat{\sigma}^{\text{RFSV}}_t - \text{ask\_vol}_t$.
   - Emit bounded position $u_t \in [-1, +1]$ and optional rough-skew calendar signal.

---

## 4. Honest Failure Modes

1. **Discrete Jump / Gap Variance Divergence:**
   Carr-Madan static replication is exact only for continuous semimartingales; sudden crypto jump-to-zero / liquidation gaps create a cubic log-return jump discrepancy $O((\Delta S / S)^3)$ between log-contract payoff and realized quadratic variation.
2. **Finite-Sample & Microstructure Bias in Hurst Estimation:**
   Close-to-close realized volatility estimated over overlapping rolling windows introduces mechanical autocorrelation that biases naive $\hat{H}$ upward, whereas high-frequency bid-ask bounce biases $\hat{H}$ downward. Real-data development must use non-overlapping Parkinson/Garman-Klass or intraday realized variance estimators (`rv_series`) with matched lag horizons.
3. **Crypto Options Liquidity & Wing Truncation:**
   On Deribit/OKX/Bybit, far-OTM wings ($\ge 3\sigma\sqrt{T}$) often carry wide spreads (`10–30%` of premium) or zero bids, inflating `replication_spread_vol_pts` and forcing `wing_truncation_warning = True`. Selling uncapped variance without deep wing coverage risks unbounded gap drawdowns.
4. **Inverse Coin-Margined Convexity:**
   Deribit BTC/ETH options settle in coin rather than USDC; during a $-40\%$ spot crash, coin-margined short variance liabilities expand nonlinearly in $1/S$ as collateral USD value drops (`GROUND_TRUTH.md` §1.2; `STRAT_VOL_DISPERSION_RV.md` §5.3).
5. **Unverified Venue Fee Schedules:**
   Per `GROUND_TRUTH.md` §1.2, Deribit, OKX, and Bybit options fee schedules are unverified in `apex/venue_profiles.py` and `order_path = "none"`.

---

## 5. Pre-Registration Controls, Verification Gates & Kill Criteria (`GROUND_TRUTH.md` §5)

- **Mandatory Offline Unit & Causality Tests (`tests/test_rough_vol_variance_arb.py`):**
  1. Flat-vol Black-Scholes option chain ($\sigma = 0.60$) recovers exact fair vol `0.60` within `< 0.5` vol points (both $r = 0$ and $r > 0$).
  2. Exact Cholesky-simulated fBm rough-vol ($H = 0.15$) vs Brownian ($H = 0.50$) vs persistent ($H = 0.75$) cleanly separates `ROUGH` ($H < 0.30$) from `BROWNIAN` ($H \approx 0.50$) and `PERSISTENT` ($H > 0.60$).
  3. Skew term-structure arbitrage detector flags an artificially spiked `3d` skew relative to $T^{H - 0.5}$ as `SELL_FRONT_BUY_BACK_SKEW` with mandatory crash-wing protection, while returning `FLAT` on sub-spread noise.
  4. **Mandatory `GROUND_TRUTH.md` §6.5 Lookahead Shuffling Invariance:** Scrambling, corrupting, or truncating future data strictly after $t_0$ leaves `estimate_hurst_exponent_causal`, `estimate_hurst_series_causal`, and `simulate_variance_arb_stream_causal` bit-for-bit identical for all indices $\le t_0$.
  5. Strict `json.dumps(..., allow_nan=False)` across all public outputs and AST zero-I/O / zero-network / zero-RNG purity audit.
- **Future Real-Data Research Gates (not run here; requires main-agent registration in `docs/HL_EDGE.md` first):**
  - Splits: Development `2021-01-01` to `2024-06-30`; locked single-use holdout `2024-07-01` to `2026-09-30` guarded by `apex.validation.holdout.open_once`.
  - Pass bar: `PORTFOLIO_GATES` (Net Sharpe $> 0.75$ dev / $> 0.50$ holdout, PF $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ at firm `REGISTRY_TRIALS` with `FIRM_SR_SD = 0.91`, bootstrap 95th-pct max DD $< 25\%$, $\ge 100$ trades, positive at `2x` costs and `1-day-late` execution, shuffled-label control mean $\le 0$).
  - Immediate kill criteria: any causality breach, non-zero shuffled-label edge, negative Sharpe at `2x` costs, or uncapped short-variance loss breaching risk envelope.
  - Passing earns **only** a paper shadow run, never live capital or order routing without explicit owner authorization.
