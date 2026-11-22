# Pre-Registration & Mathematical Specification: `macro_cross_asset_alpha` — Cross-Asset Macro / HIP-3 TradFi Session Spillover & Crypto Breadth Rotation Engine (Edge #6)

**Status:** DRAFT pre-registration only (`docs/pending/STRAT_MACRO_CROSS_ASSET_ALPHA.md`). Not merged into `docs/HL_EDGE.md`, firm trial count in `apex/trials.py` unchanged, not executed on live/holdout market data, zero live order path (`order_path = "paper"` / offline simulation only).
**Implementation:** [`apex/strategies/macro_cross_asset_alpha.py`](../../apex/strategies/macro_cross_asset_alpha.py) (pure causal Python: stdlib + `numpy`/`pandas` only; zero I/O, zero network, zero key/wallet/signing access, JSON-safe summary outputs).
**Verification Suite:** [`tests/test_macro_cross_asset_alpha.py`](../../tests/test_macro_cross_asset_alpha.py) (offline deterministic unit tests, session clock coverage, Risk-Off shock response, funding-crowding brake, hard cap & neutrality invariants, HIP-3 growth-vs-standard fee sensitivity, mandatory `GROUND_TRUTH.md §0.6` bit-for-bit lookahead shuffling test, shuffled-label null control, and static AST zero-I/O/network/signing audit).

---

## 1. Executive Hypothesis, Counterparties & Portfolio Role

APEX operates across a unified Hyperliquid cross-margin universe combining 24/7 native crypto perpetuals (`BTC`, `ETH`, altcoins) with 24/7 HIP-3 builder-deployed TradFi perpetuals (`xyz:SP500`, `xyz:NVDA`, `xyz:GOLD`). Standalone crypto-only carry, mean-reversion, and dispersion sleeves suffer two structural vulnerabilities: (i) exogenous TradFi risk-off shocks (US equity drawdowns paired with safe-haven gold bids) transmit rapidly into high-beta altcoins, and (ii) fragmented weekend/overnight liquidity across 24/7 crypto venues vs. session-bound TradFi cash markets creates recurring lead-lag dislocations at the London and New York opens.

Edge #6 decomposes these cross-asset dynamics into **three strictly causal, orthogonal sleeves**:

1. **Sleeve 1 — 24/7 Crypto <-> TradFi Session Spillover (`xyz:SP500`, `xyz:NVDA`, `xyz:GOLD`, `BTC`, `ETH`):**
   - Outside core US cash hours (`WEEKEND_CRYPTO_ONLY`, `AFTER_HOURS`, `ASIA`), US equity/semiconductor HIP-3 perpetuals (`xyz:SP500`, `xyz:NVDA`) trade on thin crypto-native books whose external oracle is stale (`apex/venue_calendar.py:3-5`), while `BTC`/`ETH` absorb continuous global macro news 24/7.
   - At the transition into `LONDON` and `NY_RTH` (when institutional TradFi liquidity returns and the equity oracle snaps back to live prices), Sleeve 1 measures the strictly causal off-hours crypto-vs-TradFi beta-adjusted dislocation and takes dollar-neutral spillover exposure across HIP-3 equities (`xyz:SP500`, `xyz:NVDA`) against safe-haven `xyz:GOLD` (gated by positive rolling equity-crypto correlation), while strictly freezing new HIP-3 entries during thin weekend/after-hours sessions.
   - **Counterparty:** Passive/retail weekend HIP-3 order flow and slow cross-asset allocators repricing equity risk only after cash markets open.

2. **Sleeve 2 — Cross-Asset Risk-On / Risk-Off Macro Regime Filter (`BTC` vs. `xyz:SP500` vs. `xyz:GOLD`):**
   - Continuously measures strictly causal rolling equity-crypto correlation ($\hat{\rho}^{\text{eq}}_t$), the Gold safe-haven bid ratio ($G^{\text{ratio}}_t$), equity/crypto directional trend, and short-to-long realized volatility expansion ($\text{VR}_t$).
   - Emits a bounded regime score $\text{macro\_score}_t \in [-1, +1]$, discrete regime tag (`RISK_ON`, `NEUTRAL`, `RISK_OFF`), and smooth risk-scale multiplier $\text{risk\_scale}_t \in [0.25, 1.0]$ that scales down gross exposure and altcoin beta exposure automatically during Risk-Off shocks (e.g., `xyz:SP500` crash + `xyz:GOLD` surge).
   - **Role:** Portfolio-level macro governor protecting directional and altcoin rotation risk without relying on discretionary overrides.

3. **Sleeve 3 — Causal Altcoin Breadth & BTC-Dominance Rotation (Funding-Crowding Gated):**
   - Measures strictly causal rolling advance-decline breadth and altcoin-vs-BTC outperformance thrust ($B^{\text{thrust}}_t \in [-1, +1]$) combined with risk-adjusted relative-strength momentum vs. `BTC`.
   - When breadth thrust expands in Risk-On regimes, rotates dollar-neutral / beta-bounded exposure toward relative-strength breadth leaders; when breadth narrows (rising BTC dominance) or macro regime shifts Risk-Off, rotates defensively toward majors (`BTC`, `ETH`, low-beta resilience) vs. weak high-beta laggards.
   - **Funding-Crowding Brake:** Refuses to chase hyper-crowded positive-funding tops by smoothly decaying long alpha and tightening per-coin upper weight bounds to $0.0$ once trailing funding exceeds the crowding ceiling (preventing positive-funding blow-off tops from entering the long book even after dollar-neutral projection).
   - **Counterparty:** Late retail momentum chasers paying extreme positive perpetual funding into exhausted altcoin tops and panicked sellers during BTC-dominance flight-to-quality squeezes.

---

## 2. Clock Conventions, UTC Session Partition & Risk Envelope (`GROUND_TRUTH.md` §2, §4, §6)

- **Time zone:** Naive UTC everywhere (`GROUND_TRUTH.md` preamble). Timezone-aware inputs are converted deterministically to UTC before classification.
- **Deterministic UTC Session Clock (`classify_utc_session`):** Every UTC timestamp maps exhaustively and deterministically to one of five non-overlapping sessions:

| Session Tag | UTC Schedule | Economic Interpretation |
|---|---|---|
| `WEEKEND_CRYPTO_ONLY` | Saturday `00:00` – Sunday `23:59:59` UTC (`weekday in {5, 6}`) | 24/7 crypto price discovery only; NYSE/TradFi cash closed, HIP-3 equity oracles stale & depth thin |
| `ASIA` | Mon–Fri `[00:00, 07:00)` UTC | Tokyo / Hong Kong / Singapore session; post-NY digest and Asian crypto/gold flows |
| `LONDON` | Mon–Fri `[07:00, 13:30)` UTC | European open & US equity pre-market; early macro spillover transmission into TradFi |
| `NY_RTH` | Mon–Fri `[13:30, 20:00)` UTC | US core equity cash session (exact EDT `09:30–16:00 ET`); live HIP-3 equity oracle & peak TradFi depth |
| `AFTER_HOURS` | Mon–Fri `[20:00, 24:00)` UTC | US post-market / pre-Asia handoff; thinning TradFi depth, reverse NY-to-crypto digest |

- **Closed-bar causality (`GROUND_TRUTH.md §2, §6.1`):** Every bar is labelled by its open time and becomes observable only at bar close. All rolling correlations, betas, volatilities, breadth scores, macro scores, and target weights at bar $t$ use **strictly** data with index $\le t$ (plus optional `funding_lag >= 0` for delayed archive funding feeds).
- **Execution lag:** Target weights $w_t$ decided at bar $t$ close are executed at bar $t + 1$ (`held_t = weights.shift(1 + signal_lag)`), earning bar $t + 1$'s return and funding.
- **Funding sign convention (`GROUND_TRUTH.md §1.1, §2`):** Rates $f_{i,t}$ are per-bar settlement rates as published. **A long pays $f_{i,t} \cdot \text{notional}$ when $f_{i,t} > 0$**, a short receives:
  $$\text{funding\_pnl}_t = -\sum_i \text{held}_{i,t} \cdot f_{i,t}.$$
- **Mainnet pilot risk envelope (`GROUND_TRUTH.md §4`):**
  - Single-coin cap: $|w_{i,t}| \le c_{\max} = 0.05$ (5% of equity per coin).
  - Portfolio gross cap: $\sum_i |w_{i,t}| \le G_{\max} = 2.0$ (2.0x gross).
  - Dollar neutrality: $\sum_i w_{i,t} = 0$ (when `dollar_neutral = True`, default).
  - Bounded BTC beta: $|\sum_i \hat{\beta}_{i,t} w_{i,t}| \le \text{risk\_scale}_t \cdot \beta_{\max}$ (default $\beta_{\max} = 0.20$, strictly tightened in Risk-Off).
  - External OMS/risk kill switches (outside pure signal layer): 10% max drawdown, 3% daily loss stop, `MARGIN_MAX = 0.80`, `HALT` / `FLATTEN` reduce-only enforcement.

---

## 3. Exact Mathematical Specification

### 3.1 Sleeve 2 — Cross-Asset Macro Regime Filter (`compute_macro_regime_causal`)

Given strictly aligned close series $(P^{\text{BTC}}_t, P^{\text{SP}}_t, P^{\text{GLD}}_t)$ for `BTC`, `xyz:SP500`, and `xyz:GOLD`, define causal bar log returns $r^{(k)}_t = \ln(P^{(k)}_t / P^{(k)}_{t-1})$ for $k \in \{\text{BTC}, \text{SP}, \text{GLD}\}$ (masked to `NaN` if either price is non-positive or non-finite). Fix main lookback window $W \ge 4$ (default $W = 48$ bars) and short shock window $L_s = \max(4, \min(W // 4, W - 1))$ (default $L_s = 12$ for $W = 48$).

At every bar $t \ge W$:

1. **Strictly Causal Rolling Equity-Crypto Correlation ($\hat{\rho}^{\text{eq}}_t$):**
   $$\hat{\rho}^{\text{eq}}_t = \operatorname{Corr}\!\left(r^{\text{BTC}}_{[t-W+1 : t]},\; r^{\text{SP}}_{[t-W+1 : t]}\right) \in [-1, +1]$$
   (set to `0.0` if either window series has zero variance $\le 10^{-12}$, e.g. stale flat prints).

2. **Gold Safe-Haven Bid Ratio ($G^{\text{ratio}}_t$) & Safe-Haven Component ($s^{\text{haven}}_t$):**
   Let $R^{(k)}_{L_s, t} = \sum_{s=t-L_s+1}^{t} r^{(k)}_s = \ln(P^{(k)}_t / P^{(k)}_{t - L_s})$ and $\Delta r_s = r^{\text{GLD}}_s - r^{\text{SP}}_s$.
   $$G^{\text{ratio}}_t = \exp\!\left(R^{\text{GLD}}_{L_s, t} - R^{\text{SP}}_{L_s, t}\right) = \frac{P^{\text{GLD}}_t / P^{\text{GLD}}_{t-L_s}}{P^{\text{SP}}_t / P^{\text{SP}}_{t-L_s}}$$
   With causal spread volatility $\hat{\sigma}_{\text{spread}, t} = \max\!\left(\operatorname{std}_{[t-W+1:t]}(\Delta r)\sqrt{L_s},\; 0.005\right)$:
   $$s^{\text{haven}}_t = \tanh\!\left(\frac{R^{\text{SP}}_{L_s, t} - R^{\text{GLD}}_{L_s, t}}{1.5 \cdot \hat{\sigma}_{\text{spread}, t}}\right) \in (-1, +1).$$
   - $G^{\text{ratio}}_t > 1$ (Gold surges / SP500 crashes) $\implies s^{\text{haven}}_t < 0$ (Risk-Off).
   - $G^{\text{ratio}}_t < 1$ (SP500 rallies / Gold lags) $\implies s^{\text{haven}}_t > 0$ (Risk-On).

3. **Equity & Crypto Risk-Asset Trend Component ($s^{\text{trend}}_t$):**
   With $\hat{\sigma}^{\text{long}}_{\text{SP}, t} = \operatorname{std}_{[t-W+1:t]}(r^{\text{SP}})$ and $\hat{\sigma}^{\text{long}}_{\text{BTC}, t} = \operatorname{std}_{[t-W+1:t]}(r^{\text{BTC}})$:
   $$z^{\text{SP}}_t = \frac{R^{\text{SP}}_{L_s, t}}{\max(\hat{\sigma}^{\text{long}}_{\text{SP}, t}\sqrt{L_s},\; 0.004)}, \qquad z^{\text{BTC}}_t = \frac{R^{\text{BTC}}_{L_s, t}}{\max(\hat{\sigma}^{\text{long}}_{\text{BTC}, t}\sqrt{L_s},\; 0.008)}$$
   $$s^{\text{trend}}_t = \tanh\!\left(\frac{0.55\, z^{\text{SP}}_t + 0.45\, z^{\text{BTC}}_t}{1.75}\right) \in (-1, +1).$$

4. **Realized Volatility Expansion Ratio ($\text{VR}_t$) & Cross-Asset Vol Ratio:**
   Let $\hat{\sigma}^{\text{short}}_{k, t} = \operatorname{std}_{[t-L_s+1:t]}(r^{(k)})$.
   $$\text{VR}_t = \frac{1}{2}\!\left(\frac{\hat{\sigma}^{\text{short}}_{\text{SP}, t}}{\max(\hat{\sigma}^{\text{long}}_{\text{SP}, t}, 10^{-6})} + \frac{\hat{\sigma}^{\text{short}}_{\text{BTC}, t}}{\max(\hat{\sigma}^{\text{long}}_{\text{BTC}, t}, 10^{-6})}\right), \qquad \text{btc\_sp500\_vol\_ratio}_t = \frac{\hat{\sigma}^{\text{long}}_{\text{BTC}, t}}{\max(\hat{\sigma}^{\text{long}}_{\text{SP}, t}, 10^{-6})}$$
   $$s^{\text{vol}}_t = -\tanh\!\left(\frac{\text{VR}_t - 1.05}{0.45}\right) \in (-1, +1).$$

5. **Equity-Crypto Contagion Penalty, Bounded Macro Score & Risk Scale:**
   $$\text{contagion\_pen}_t = \max(0, \hat{\rho}^{\text{eq}}_t) \cdot \max\!\left(0,\; -\min\!\left(s^{\text{haven}}_t,\; \tanh(z^{\text{SP}}_t / 1.5)\right)\right) \in [0, 1]$$
   $$\text{macro\_score}_t = \operatorname{clip}\!\left(0.45\, s^{\text{haven}}_t + 0.35\, s^{\text{trend}}_t + 0.20\, s^{\text{vol}}_t - 0.35\, \text{contagion\_pen}_t,\; -1.0,\; +1.0\right)$$
   - **Discrete regime:** `RISK_ON` if $\text{macro\_score}_t \ge +0.20$; `RISK_OFF` if $\text{macro\_score}_t \le -0.20$; `NEUTRAL` otherwise (including warmup bars $t < W$, where $\text{macro\_score}_t = 0.0$).
   - **Monotone risk-scale multiplier:**
     $$\text{risk\_scale}_t = 0.25 + 0.375 \cdot (\text{macro\_score}_t + 1.0) \in [0.25, 1.00].$$
     Warmup / exact neutral ($\text{macro\_score}_t = 0.0$) yields $\text{risk\_scale}_t = 0.625$; deep Risk-Off ($\text{macro\_score}_t \to -1.0$) drives $\text{risk\_scale}_t \to 0.25$; strong Risk-On ($\text{macro\_score}_t \to +1.0$) unlocks $\text{risk\_scale}_t \to 1.00$.

---

### 3.2 Sleeve 1 — 24/7 Crypto <-> TradFi Session Spillover (`compute_session_spillover_weights_causal`)

Let $r^{\text{anchor}}_t$ be the causal crypto macro anchor return ($0.65\, r^{\text{BTC}}_t + 0.35\, r^{\text{ETH}}_t$ when `ETH` is present, else $r^{\text{BTC}}_t$). Track the strictly causal off-hours accumulator since the most recent `NY_RTH` close:
- On every bar $t$, accumulate cumulative log returns $R^{\text{anchor}}_{\text{off}, t}$ and $R^{(j)}_{\text{off}, t}$ for each HIP-3 equity proxy $j \in \{\text{xyz:SP500}, \text{xyz:NVDA}\}$, resetting cleanly upon transitioning out of `NY_RTH` into `AFTER_HOURS` (using only strictly past session transitions $\le t$). Continuing to accumulate returns through `NY_RTH` ensures the dislocation closes automatically as soon as HIP-3 equity prices catch up to the off-hours crypto move.
- Estimate causal rolling beta $\hat{\beta}^{\text{sp}}_{j, t} = \operatorname{clip}(\operatorname{Cov}_W(r^{(j)}, r^{\text{anchor}}) / \operatorname{Var}_W(r^{\text{anchor}}), 0.0, 2.5)$ and volatility $\hat{\sigma}_{j, t} = \operatorname{std}_W(r^{(j)})$.
- **Crypto-to-TradFi Lead Dislocation:**
  $$z^{\text{lead}}_{j, t} = \operatorname{clip}\!\left(\frac{\hat{\beta}^{\text{sp}}_{j, t}\, R^{\text{anchor}}_{\text{off}, t} - R^{(j)}_{\text{off}, t}}{\max(\hat{\sigma}_{j, t}\sqrt{\max(1, N_{\text{off}, t})},\; 0.004)},\; -3.0,\; +3.0\right)$$
- **Session-Gated Allocation Rules:**
  - **`WEEKEND_CRYPTO_ONLY` / `AFTER_HOURS` (off-hours freeze):** When `spillover_offhours_freeze = True`, HIP-3 target weights decay to `0.0` (refusing to cross wide weekend/after-hours spreads against stale equity oracles).
  - **`ASIA`:** Reduced spillover activity (`0.25x` scale) reflecting partial overnight futures/gold linkage.
  - **`LONDON` & `NY_RTH`:** Active spillover transmission (`0.75x` in `LONDON`, `1.0x` in `NY_RTH`). Whenever $\hat{\rho}^{\text{eq}}_t \ge \rho_{\min}$ (default `0.10`) and $|z^{\text{lead}}_{j,t}| \ge z_{\text{thresh}}$ (default `0.75`), form raw equity leg score $u^{\text{sp}}_{j,t} = \tanh(z^{\text{lead}}_{j,t} / 1.5) \cdot \min(1.0, \hat{\rho}^{\text{eq}}_t / 0.50)$ scaled by `risk_scale_t` when $u^{\text{sp}}_{j,t} > 0$, paired oppositely against safe-haven `xyz:GOLD` (dollar-neutral across the HIP-3 spillover basket, strictly capped by `|w_i| <= max_coin` and `gross <= spillover_gross_budget * risk_scale_t`).

---

### 3.3 Sleeve 3 — Causal Altcoin Breadth & BTC-Dominance Rotation (`compute_breadth_rotation_weights_causal`)

Over the valid crypto universe $\mathcal{U}_t$ at bar $t$ (with BTC anchor $r_{\text{BTC}}$ and non-BTC altcoin set $\mathcal{A}_t$):

1. **Rolling Advance-Decline Breadth & Breadth Thrust:**
   Over trailing `breadth_window` ($L_b = 24$ bars):
   $$b^{\text{adv}}_t = \frac{1}{|\mathcal{A}_t|} \sum_{i \in \mathcal{A}_t} \mathbb{I}\!\left(R^{(L_b)}_{i, t} > 0\right), \qquad b^{\text{alt}}_t = \frac{1}{|\mathcal{A}_t|} \sum_{i \in \mathcal{A}_t} \mathbb{I}\!\left(R^{(L_b)}_{i, t} > R^{(L_b)}_{\text{BTC}, t}\right)$$
   Smooth causally over trailing `breadth_smooth` ($S_b = 6$) bars:
   $$B^{\text{level}}_t = 2 \cdot \left(0.50\, \bar{b}^{\text{adv}}_t + 0.50\, \bar{b}^{\text{alt}}_t\right) - 1 \in [-1, +1]$$
   $$B^{\text{thrust}}_t = \operatorname{clip}\!\left(B^{\text{level}}_t + 0.50 \cdot \left(B^{\text{level}}_t - B^{\text{level}}_{t - S_b}\right),\; -1.0,\; +1.0\right).$$

2. **Relative-Strength Momentum & Majors-vs-Alts Rotation:**
   For each valid asset $i \in \mathcal{U}_t$ with trailing volatility $\hat{\sigma}_{i, t}$ and causal rolling BTC beta $\hat{\beta}_{i, t} \in [-2, 4]$:
   $$\text{RS}_{i, t} = \frac{R^{(L_m)}_{i, t} - R^{(L_m)}_{\text{BTC}, t}}{\max(\hat{\sigma}_{i, t}\sqrt{L_m},\; 0.005)}, \qquad z^{\text{RS}}_{i, t} = \operatorname{zscore}_{\text{xs}}(\text{RS}_{\cdot, t}) \in [-4, 4].$$
   Define the defensive quality tilt $q_{i, t} = +1.0$ for majors (`BTC`, `ETH`) and $q_{i, t} = -0.5 \cdot \operatorname{zscore}_{\text{xs}}(\hat{\beta}_{\cdot, t})$ for alts. With defensive blend weight $\psi_t = \operatorname{clip}(0.50 (1 - B^{\text{thrust}}_t)(1.25 - 0.50\, \text{risk\_scale}_t), 0.0, 0.85)$:
   $$u^{\text{base}}_{i, t} = (1 - \psi_t)\, z^{\text{RS}}_{i, t} + \psi_t\, \left(0.50\, z^{\text{RS}}_{i, t} + 0.50\, q_{i, t}\right).$$

3. **Funding-Crowding Brake (Alpha Decay + Exact Upper Box Enforcement):**
   Let $\bar{f}_{i, t}$ be the causal rolling mean of `funding_df.shift(funding_lag)` over `funding_window` bars (default `6`). With thresholds $0 < f_{\text{thresh}} < f_{\text{hard}}$ (defaults $f_{\text{thresh}} = 10^{-4}/\text{bar} = 0.01\%/\text{h} \approx 87.6\%/\text{yr}$, $f_{\text{hard}} = 3 \times 10^{-4}/\text{bar} = 0.03\%/\text{h} \approx 263\%/\text{yr}$):
   $$m^{\text{crowd}}_{i, t} = \begin{cases}
   1.0 & \text{if } \bar{f}_{i, t} \le f_{\text{thresh}} \\
   \dfrac{f_{\text{hard}} - \bar{f}_{i, t}}{f_{\text{hard}} - f_{\text{thresh}}} & \text{if } f_{\text{thresh}} < \bar{f}_{i, t} < f_{\text{hard}} \\
   0.0 & \text{if } \bar{f}_{i, t} \ge f_{\text{hard}}
   \end{cases}$$
   - **Alpha suppression:** If $u^{\text{base}}_{i, t} > 0$, scale $u_{i, t} = m^{\text{crowd}}_{i, t} \cdot u^{\text{base}}_{i, t}$; when $\bar{f}_{i,t} \ge f_{\text{hard}}$, add a contrarian crowding drag $-\min(2.0, (\bar{f}_{i,t} - f_{\text{hard}}) / f_{\text{hard}})$.
   - **Hard box cap:** Set per-coin upper weight bound $u^{\text{ub}}_{i, t} = m^{\text{crowd}}_{i, t} \cdot c_{\max}$. When $\bar{f}_{i,t} \ge f_{\text{hard}}$, $u^{\text{ub}}_{i, t} = 0.0$ strictly prohibits ANY long weight on a hyper-crowded positive-funding top even after cross-sectional neutrality projection.
   - Symmetric optional short-squeeze floor $\ell^{\text{lb}}_{i, t} = -m^{\text{short}}_{i, t} \cdot c_{\max}$ protects against chasing extreme negative funding ($\bar{f}_{i,t} \le -f_{\text{hard}}$).

4. **Exact Convex Projection (Dykstra Alternating Projection):**
   Project inverse-vol-scaled alpha $u_{i, t} / \max(\hat{\sigma}_{i, t}, 0.005)$ onto:
   $$\mathcal{C}_t = \left\{ w \in \mathbb{R}^{|\mathcal{U}_t|} :\; \mathbf{1}^\top w = 0,\;\; |\hat{\beta}_t^\top w| \le \text{risk\_scale}_t \cdot \beta_{\max},\;\; \ell^{\text{lb}}_{i,t} \le w_i \le u^{\text{ub}}_{i,t},\;\; \|w\|_1 \le \text{risk\_scale}_t \cdot G_{\max} \right\}.$$
   Because $0 \in \mathcal{C}_t$, uniform scaling by $\text{risk\_scale}_t \in [0.25, 1.0]$ preserves exact dollar neutrality, tightens the beta bound, respects asymmetric funding-brake box limits, and enforces $|w_{i,t}| \le 0.05$ and $\|w_t\|_1 \le 2.0$ to machine precision.

---

## 4. Execution Cost Model & Venue Fee Schedule (`GROUND_TRUTH.md` §1.1)

| Asset Class / Venue Profile | Taker Fee | Maker Fee | Default Slippage / Side | Off-Hours Slippage Mult | Source / Verification Status |
|---|---:|---:|---:|---:|---|
| **Hyperliquid Crypto Perps (base tier)** | **`4.5 bp`** | **`1.5 bp`** | `2.0 bp` (top-10 liquid) / `6.0 bp` (other alts) | `1.0x` (24/7 liquid) | `GROUND_TRUTH.md §1.1` (base tier; unverified in `venue_profiles.py`) |
| **HIP-3 TradFi (`xyz:*`) — Growth Mode** | **`0.9 bp`** | **`0.3 bp`** | `1.0 bp` (top-10 builder) / `3.0 bp` (top-30) / `8.0 bp` (rest) | `3.0x` during `WEEKEND_CRYPTO_ONLY` / `AFTER_HOURS` | `GROUND_TRUTH.md §1.1`, `hl_xyz.py:34,141-146` (132/143 `xyz` mkts as of 2026-11-06; deployer 30d cooldown) |
| **HIP-3 TradFi (`xyz:*`) — Standard Mode** | **`9.0 bp`** | **`3.0 bp`** | `1.0 bp` (top-10 builder) / `3.0 bp` (top-30) / `8.0 bp` (rest) | `3.0x` during `WEEKEND_CRYPTO_ONLY` / `AFTER_HOURS` | `GROUND_TRUTH.md §1.1`, `desk/execution.py:51` (Executioner conservative default) |

- **Funding schedule (`GROUND_TRUTH.md §1.1`):** Hourly UTC settlement on Hyperliquid; long pays positive rate; crypto floor `0.00125%/h` (`10.95%/yr`), cap `4%/h`; `xyz:` typical `0.5x` multiplier (`~5.48%/yr`), cap `4%/h`.
- **Mandatory cost & latency stress tests:** Every real-data evaluation MUST run:
  1. Primary conservative bar: taker fills at **HIP-3 standard (`9.0 bp`)** + crypto (`4.5 bp`) + tiered slippage.
  2. Reference bar: taker fills at **HIP-3 growth (`0.9 bp`)** + crypto (`4.5 bp`) + tiered slippage.
  3. Double-cost stress (`cost_mult = 2.0`) and delayed execution (`signal_lag = 1`).
- **Venue boundary constraints (OMS layer, not signal layer):** 5-significant-figure tick precision, venue `amount_to_precision`, `$10` minimum notional, IOC limit within 0.5% / 1% price band, zero builder code fee (`CCXT_QUIET`), unified account cross-margin only (`BUILDER_OFF` halt on first failed builder order).

---

## 5. Honest Failure Modes

1. **DST & Exchange Holiday Shifts:**
   Fixed UTC session clocks (`NY_RTH = [13:30, 20:00) UTC`, `LONDON = [07:00, 13:30) UTC`) shift by 1 hour between US Daylight Saving Time (EDT, UTC-4) and Standard Time (EST, UTC-5), UK BST/GMT, and do not account for NYSE/LSE/TSE public holidays or 13:00 ET early closes (`apex/venue_calendar.py`). During winter EST, the final cash hour (`20:00–21:00 UTC`) is tagged `AFTER_HOURS` while `13:30–14:30 UTC` is pre-market; during US holidays, `NY_RTH` fires into a closed underlying equity market with a stale oracle. Production wiring MUST intersect `classify_utc_session` with `apex/venue_calendar.us_equity_open` for live HIP-3 equity order gating.
2. **HIP-3 Thin Off-Hours Depth & Oracle Snap-Back (`GROUND_TRUTH.md §1.1`):**
   Outside NYSE core hours, `xyz:SP500` and `xyz:NVDA` oracles decouple from real equity prices and track thin venue order books before snapping sharply at the US open. Attempting to trade large size near session open or during thin off-hours risks wider realized spreads than `1–3 bp`, IOC rejections (`iocCancelRejected`, `marketOrderNoLiquidityRejected`), or `oracleRejected` order refusals.
3. **Macro Regime Whiplash & Rolling-Window Lag:**
   A 48-bar rolling window reacts with inherent lag to sharp V-shaped macro reversals (e.g., surprise FOMC/CPI pivots or rapid geopolitical de-escalation): `risk_scale` can bottom near local market troughs and remain dampened through the initial rebound. Conversely, sudden Day-1 crypto-idiosyncratic shocks (exchange insolvency, stablecoin depeg) occurring while `xyz:SP500` is flat may take several bars for realized vol expansion to pull `risk_scale` to `0.25`.
4. **HIP-3 Growth-Mode Expiry (10x Fee Jump):**
   Growth-mode fees (`0.9 bp` taker / `0.3 bp` maker) are controlled by the builder deployer with only a 30-day cooldown (`GROUND_TRUTH.md §1.1`). If `xyz:SP500` or `xyz:NVDA` exits growth mode to standard (`9.0 bp` taker), turnover-heavy session spillover trades can flip from positive to negative expected value immediately.
5. **Unstable Equity-Crypto Correlation Sign Flips:**
   Equity-crypto correlation alternates across macro cycles between strong positive (`+0.6` to `+0.8` during liquidity tightening) and near-zero/negative (`-0.2` to `+0.2` during crypto-native bull runs or bank-stress rallies). Sleeve 1's correlation gate mitigates false signals, but fast regime transitions can still generate transient whipsaw losses.
6. **Crowded Short Squeezes & Small-Cap Liquidity Cliffs:**
   While the funding-crowding brake blocks chasing hyper-crowded positive-funding longs, rapid short-covering rallies in illiquid altcoins can still cause adverse slippage and beta-hedge tracking error when altcoin betas jump nonlinearly.
7. **Unpriced Venue Tail Risks (`GROUND_TRUTH.md §1.1`):**
   Auto-deleveraging (ADL), perp delistings, isolated-only builder margin restrictions under unified accounts, and cross-margin liquidation cascades are not modeled in closed-bar simulations.

---

## 6. Pre-Registration Controls, Validation Protocol & Kill Criteria (`GROUND_TRUTH.md` §5)

### 6.1 Data Splits & Single-Use Holdout Discipline
- **Crypto Perp Universe (Sleeve 3):** Development `2022-03-01` to `2024-12-31`; locked single-use holdout `2025-01-01` to `2026-09-30`.
- **HIP-3 TradFi + Cross-Asset Universe (Sleeves 1 & 2):** Development through `2026-06-30`; locked single-use holdout `2026-07-01` to `2026-11-06` (matching `hl_xyz.py:32`), followed by out-of-sample forward shadow accumulation.
- **Holdout Guard:** Every holdout split is opened **at most once**, strictly after development passes ALL gates, recorded through `apex.validation.holdout.open_once` prior to reading holdout data.

### 6.2 Mandatory Controls (Before Any Real-Data Claim)
1. **Bit-for-Bit Lookahead Shuffling Invariance (`GROUND_TRUTH.md §0.6`):** Scrambling any subset of prices, macro series, or funding strictly after cutoff $t_0$ must leave every macro regime metric, spillover weight, breadth weight, and simulated PnL at $\le t_0$ bit-for-bit identical (`check_exact=True`).
2. **Shuffled-Label Null Control:** Independently permuting cross-sectional returns and funding across $\ge 50$ deterministic draws must produce mean gross PnL statistically indistinguishable from zero and strictly negative mean net Sharpe after costs; the real signal must exceed the 95th percentile of the null.
3. **Component Ablations:**
   - Sleeve 2 macro filter must strictly reduce left-tail drawdown / CVaR-5% during Risk-Off equity+crypto drawdowns relative to an unscaled (`risk_scale = 1.0`) book.
   - Sleeve 3 funding-crowding brake must reduce funding cost drag and peak-to-trough loss on hyper-crowded positive-funding episodes relative to an unbraked momentum book.
   - Sleeve 1 must be reported separately under both HIP-3 growth (`0.9 bp`) and standard (`9.0 bp`) taker tiers.

### 6.3 Pass Bar & Pre-Registered Kill Criteria
Passing requires ALL of `PORTFOLIO_GATES` (`GROUND_TRUTH.md §5`) plus cross-asset-specific bars:
- **Development gates:** Net Sharpe $> 0.75$, Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ evaluated at live firm `REGISTRY_TRIALS` (`FIRM_SR_SD = 0.91`), bootstrap 95th-percentile max drawdown $< 25\%$, $\ge 100$ trades, positive net Sharpe at `2x` execution costs AND `1-bar-late` execution, shuffled-label control mean net Sharpe $\le 0$.
- **Holdout survival:** Net Sharpe $> 0.50$, positive at `2x` costs and `1-bar-late` execution, max drawdown $< 25\%$.
- **Immediate Kill Criteria (retire without post-hoc tuning):**
  1. Any failure of bit-for-bit lookahead invariance or non-zero gross alpha on shuffled labels.
  2. Net Sharpe $\le 0$ under `2x` costs or `1-bar-late` execution on development.
  3. Sleeve 1 fails to survive `HIP-3 standard (9.0 bp)` taker fees AND cannot be strictly gated to verified active growth-mode markets with positive net Sharpe at `2x` growth costs (`1.8 bp` + slippage).
  4. Sleeve 2 macro filter fails to lower max drawdown or CVaR-5% in equity/crypto Risk-Off episodes relative to the unscaled baseline.
  5. Holdout failure (logged transparently as `FAILS HOLDOUT`; zero post-hoc threshold tuning on holdout).

### 6.4 Registration & Authorization Boundary
- **Cluster count:** Three distinct trial clusters upon main-agent merge into `docs/HL_EDGE.md` (`macro_session_spillover`, `macro_regime_filter`, `crypto_breadth_rotation`). Neither `docs/HL_EDGE.md` nor `apex/trials.py` is edited by this draft.
- **No capital authorization:** Passing offline tests, development, and holdout earns **only** a forward paper shadow run — never funded live orders, mainnet arming, or live risk-limit modifications without explicit owner authorization (`AGENTS.md`).
