# Pre-Registration Math Spec: `STRAT_CRYPTO_FACTOR_MODEL` (Edge #12) — Systematic Multi-Factor Crypto Cross-Sectional Model with Fama-MacBeth Attribution

- **Status:** Pre-registration draft (`docs/pending/STRAT_CRYPTO_FACTOR_MODEL.md`) written strictly **before** any production historical or holdout evaluation (`docs/GROUND_TRUTH.md` §0.3, §5, §6.6).
- **Registry Governance:** One cluster, one trial. The main agent merges this spec into `docs/HL_EDGE.md`, assigns the cluster number, and increments `apex/trials.py:REGISTRY_TRIALS` by `+1` (currently `320` as of checkout `c9bcfc4`). Agents do not edit `docs/HL_EDGE.md` or `apex/trials.py`.
- **Deployment Posture:** Ships **OFF / research-only** (`apex/strategies/crypto_factor_model.py` is pure offline math: Python stdlib + numpy/pandas only, zero I/O, zero network, zero wallet/signing/order routing). Passing research gates earns a forward paper shadow run only — never owner capital without explicit authorization (`AGENTS.md`, `docs/GROUND_TRUTH.md` §5).

---

## 1. Economic Hypothesis

Cross-sectional perpetual futures returns in crypto are driven by a small set of persistent economic premia rooted in market-maker inventory financing, investor underreaction and short-horizon liquidation overreaction, leverage constraints, market microstructure resilience, protocol cash-flow accrual, and structural tokenomics supply overhang:

1. **Funding Carry (`carry_yield`):** Perpetual funding transfers cash hourly between longs and shorts to anchor perp prices to spot/oracle (`GROUND_TRUTH.md` §1.1). Because retail leverage is structurally directional and market-makers demand a risk premium to warehouse inventory, persistent funding premia over-compensate liquidity providers: going long negative-funding coins and short positive-funding coins harvests carry beyond subsequent basis convergence.
2. **Volatility-Scaled Skip-Momentum (`skip_momentum`):** Medium-horizon (30-day) trend continuation captures slow capital rotation and narrative diffusion across crypto sectors, while explicitly skipping the most recent 1-day return removes high-frequency liquidation cascades and microstructure mean-reversion noise. Scaling by trailing realized volatility prevents high-volatility lottery tokens from dominating the cross-section.
3. **Low-Volatility / Betting Against Beta (`low_vol_bab`):** Following Frazzini & Pedersen (2014), leverage-constrained and lottery-seeking crypto traders overpay for high-beta, high-volatility altcoins instead of applying leverage to lower-beta assets. Buying low-volatility, low-BTC-beta perpetuals and shorting high-volatility, high-beta perpetuals (while neutralizing portfolio BTC beta) harvests the embedded leverage-aversion premium.
4. **Liquidity Efficiency (`liquidity_efficiency`):** Combining **Volume-to-Open-Interest turnover** ($\text{Vol}/\text{OI}$) with inverse **Amihud (2002) illiquidity** distinguishes genuinely deep, two-way institutional liquidity from crowded, trapped-OI liquidation air pockets. High-efficiency assets suffer lower adverse selection and exhibit superior resilience during macro risk-off cascades.
5. **Protocol Fee-Revenue Value (`protocol_value`):** Protocols generating high annualized on-chain fees/revenue relative to Fully Diluted Valuation ($\text{fees}_{\text{ann}} / \text{FDV}$) carry fundamental cash-flow backing relative to purely speculative high-FDV governance tokens. When fundamental tables are unavailable in a given research panel, this factor degrades gracefully to `NaN` and receives `0.0` effective weight.
6. **Net Supply Yield (`net_supply_yield`):** Continuous token emissions and pre-announced cliff unlocks impose mechanical sell pressure from early investors, foundations, and liquidity-mining recipients. Going long scarce, non-dilutive or net-deflationary assets and short high-emission unlock sinks captures structural supply-overhang alpha.

Combining six weakly correlated, economically distinct factors reduces single-factor drawdown regimes, while **Fama-MacBeth (1973)** cross-sectional regressions with **Newey-West (1987)** HAC inference allow rigorous decomposition of which premia genuinely earn statistically significant excess returns net of collinearity.

---

## 2. Clock Domains, Units & Causal Indexing (`GROUND_TRUTH.md` §0.2 & §2)

- **Time zone:** Naive UTC everywhere (tz-aware UTC inputs are normalized to naive UTC). Monotonically increasing index required.
- **Bar convention:** Bar $t$ is labelled by its **open** timestamp and closes at $t + \Delta t$. Only fully closed bars with timestamp $\le t$ may enter factors, betas, or target weights at decision bar $t$.
- **Causal cadence inference:** Bars per day ($\text{bpd}$) is either supplied explicitly or inferred strictly from the first two timestamps $\Delta t = (t_1 - t_0)$ (never looking ahead into future timestamps): $\text{bpd} = 86{,}400 / \Delta t_{\text{sec}}$, giving $\text{bars\_per\_year} = 365 \cdot \text{bpd}$ (24/7 crypto perpetuals: `365` for daily UTC close bars, `8,760` for 1-hour bars).
- **Simple bar returns:** For alive assets ($P_{i,t} > 0$, finite):
  $$r_{i,t} = \frac{P_{i,t}}{P_{i,t-1}} - 1.$$
  Missing or non-positive prices are never forward-filled across delisting gaps.
- **Decision-to-execution causality:** Target weights $w(t)$ formed strictly from data $\le t$ execute at the $t \to t+1$ transition:
  - Held position during bar $t+1$: $h(t+1) = w(t - \text{signal\_lag})$ (default `signal_lag = 0`; set `1` for 1-bar-late arrival-latency stress), with $h(t) = 0$ prior to first decision.
  - Bar $t+1$ realizes price PnL $\sum_j h_{t+1,j}\, r_{t+1,j}$ and funding PnL $-\sum_j h_{t+1,j}\, f_{t+1,j}$ (long pays positive funding rate, `GROUND_TRUTH.md` §1.1).
  - Rebalance turnover $\text{TO}_{t+1} = \|h(t+1) - h^{\text{prev}}(t)\|_1$ incurs venue execution fees and spread/slippage at bar $t+1$.
- **Arrival latency for slower tables:** Fundamental and emission tables are aligned to `prices_df.index` strictly via causal forward-fill (`method="ffill"`, never `bfill`). Tidy long-form tables containing an `available_at` / `published_at` column enforce $\text{effective\_ts} = \max(\text{as\_of}, \text{available\_at})$ so no record enters before publication (`GROUND_TRUTH.md` §6.1).

---

## 3. Exact Mathematical Specification

### 3.1 Cross-Sectional Winsorized Rank/Z-Score Standardization

All six raw factor panels are transformed strictly bar-by-bar at time $t$ (using ONLY bar $t$'s finite eligible cross-section $E_t$, requiring $|E_t| \ge \text{min\_assets}$, default `3`). Let $x \in \mathbb{R}^M$ ($M = |E_t|$) be the raw cross-sectional vector at bar $t$:

1. **Degenerate guard:** If $\max(x) - \min(x) \le 10^{-12}$, output $z_i = 0$ for all $i \in E_t$.
2. **Two-stage winsorization:**
   - Quantile clip to $[q_\alpha, q_{1-\alpha}]$ (default $\alpha = 0.05$, linear interpolation; skipped only if $q_\alpha \ge q_{1-\alpha}$ on tiny cross-sections).
   - Robust MAD guard: if $\text{MAD} = \text{median}(|x_w - \text{median}(x_w)|) > 10^{-12}$, clamp to $\text{median}(x_w) \pm 5 \cdot (1.4826 \cdot \text{MAD})$.
3. **Winsorized z-score:**
   $$z^{\text{win}}_i = \frac{x^{\text{win}}_i - \bar{x}^{\text{win}}}{\text{sd}_{\text{ddof}=1}(x^{\text{win}})}.$$
4. **Blom rank-normal score (tie-safe average ranks $r_i \in [1, M]$):**
   $$u_i = \frac{r_i - 3/8}{M + 1/4}, \qquad \tilde{z}^{\text{rank}}_i = \Phi^{-1}(u_i), \qquad z^{\text{rank}}_i = \frac{\tilde{z}^{\text{rank}}_i - \bar{\tilde{z}}^{\text{rank}}}{\text{sd}_{\text{ddof}=1}(\tilde{z}^{\text{rank}})}.$$
5. **Hybrid rank/z-score blend & final bounded re-standardization:**
   $$z^{\text{mix}}_i = \frac{1}{2} z^{\text{win}}_i + \frac{1}{2} z^{\text{rank}}_i,$$
   clipped to $[-z_{\max}, +z_{\max}]$ ($z_{\max} = 3.0$), centered to exact cross-sectional mean $0$, rescaled to unit sample standard deviation, and softly clamped inside $[-z_{\max}, +z_{\max}]$ (preserving zero mean).

This construction is monotone in raw cross-sectional rank, immune to extreme crypto right-tail outliers (e.g., 500% APR meme funding or 1000x FDV ratios), exact mean $0$ / unit scale, and 100% strictly causal (bar $t$ only).

### 3.2 The Six Causal Cross-Sectional Factors (`compute_crypto_factors_causal`)

Let `alive(i, t)` denote finite $P_{i,t} > 0$. Every factor is masked to `NaN` wherever `not alive(i, t)`.

#### Factor 1: `carry_yield` (Lagged Trailing Annualized Funding Carry)
- Input: `funding_df` (per-bar funding rate $f_{i,\tau}$: hourly settlement on 1h bars or daily sum of 24 hourly Hyperliquid settlements on 1d bars; positive means longs pay shorts).
- Window: $W_c = \max(1, \text{round}(7 \cdot \text{bpd}))$ bars (optional extra lag `carry_lag_bars`, default `0`).
- Raw signal:
  $$\text{raw\_carry}_{i, t} = -\left(\frac{1}{W_c}\sum_{\tau = t - W_c + 1}^{t} f_{i, \tau - \ell}\right) \cdot (365 \cdot \text{bpd}).$$
- Standardized cross-sectionally via §3.1. When `funding_df is None`, returns an all-`NaN` DataFrame aligned to `prices_df`.

#### Factor 2: `skip_momentum` (Volatility-Scaled 30d-Skip-1d Momentum)
- Windows: $L_{\text{mom}} = \max(2, \text{round}(30 \cdot \text{bpd}))$, $L_{\text{skip}} = \max(0, \text{round}(1 \cdot \text{bpd}))$ with $L_{\text{skip}} < L_{\text{mom}}$.
- Cumulative return skipping the most recent 1-day reversal window:
  $$R^{\text{skip}}_{i, t} = \frac{P_{i, t - L_{\text{skip}}}}{P_{i, t - L_{\text{mom}}}} - 1.$$
- Trailing bar volatility $\hat{\sigma}_{i, t} = \text{sd}_{\text{ddof}=1}(r_{i, t - L_{\text{mom}} + 1 : t})$ scaled to the lookback horizon:
  $$\text{raw\_mom}_{i, t} = \frac{R^{\text{skip}}_{i, t}}{\max\!\left(\hat{\sigma}_{i, t}\sqrt{L_{\text{mom}} - L_{\text{skip}}},\; 10^{-4}\right)}.$$
- Standardized cross-sectionally via §3.1.

#### Factor 3: `low_vol_bab` (Inverse Realized Volatility & Low-Beta BAB)
- Volatility leg ($W_v = \max(3, \text{round}(30 \cdot \text{bpd}))$):
  $$\hat{\sigma}^{\text{ann}}_{i, t} = \text{sd}_{\text{ddof}=1}(r_{i, t - W_v + 1 : t})\sqrt{365 \cdot \text{bpd}}, \qquad u^{\text{lv}}_{i, t} = -\ln\!\left(\max(\hat{\sigma}^{\text{ann}}_{i, t}, 10^{-4})\right).$$
- Betting-Against-Beta leg ($W_\beta = \max(5, \text{round}(60 \cdot \text{bpd}))$, benchmark $r_{m, \tau} = r_{\text{BTC}, \tau}$ when `btc_col` present, else equal-weighted cross-sectional mean return):
  $$\hat{\beta}_{i, t} = \frac{\text{Cov}(r_{i, t-W_\beta+1:t},\; r_{m, t-W_\beta+1:t})}{\text{Var}(r_{m, t-W_\beta+1:t})}, \qquad \hat{\beta}^{\text{FP}}_{i, t} = 0.6\,\text{clip}(\hat{\beta}_{i, t}, -1.0, 4.0) + 0.4 \cdot 1.0,$$
  $$u^{\text{bab}}_{i, t} = -\hat{\beta}^{\text{FP}}_{i, t}.$$
- Cross-sectionally standardize $z^{\text{lv}}_t$ and $z^{\text{bab}}_t$ separately, combine equally ($0.5 z^{\text{lv}}_t + 0.5 z^{\text{bab}}_t$, falling back to whichever is finite during early warmup), and re-standardize via §3.1.

#### Factor 4: `liquidity_efficiency` (Volume-to-OI & Amihud Illiquidity Resilience)
- Window: $W_l = \max(2, \text{round}(14 \cdot \text{bpd}))$. Dollar volume $\text{DV}_{i,\tau} > 0$ from `volumes_df`.
- Amihud illiquidity resilience leg:
  $$\text{ILLIQ}_{i, t} = \frac{1}{W_l}\sum_{\tau = t - W_l + 1}^{t} \frac{|r_{i, \tau}|}{\text{DV}_{i, \tau} + 10^{-12}}, \qquad u^{\text{amihud}}_{i, t} = -\ln\!\left(\max(\text{ILLIQ}_{i, t}, 10^{-15})\right).$$
- Volume-to-OI efficiency leg (active whenever `oi_df` is supplied and positive):
  $$\text{VTOI}_{i, t} = \frac{\overline{\text{DV}}_{i, t-W_l+1:t}}{\overline{\text{OI}}_{i, t-W_l+1:t}}, \qquad u^{\text{vtoi}}_{i, t} = \ln\!\left(\max(\text{VTOI}_{i, t}, 10^{-9})\right).$$
- Standardize $z^{\text{amihud}}_t$ and $z^{\text{vtoi}}_t$, blend 50/50 where both finite (gracefully degrading to pure $z^{\text{amihud}}_t$ when `oi_df is None`), and re-standardize via §3.1.

#### Factor 5: `protocol_value` (Annualized Protocol Fee/Revenue Yield vs FDV)
- Input: optional `fundamentals_df` (wide yield panel `fees_ann / fdv`, mapping/MultiIndex `{"fees_ann": df_fees, "fdv": df_fdv}`, or tidy long-form table with causal `available_at`).
- Raw yield (requiring $\text{fdv}_{i,t} > 0$, $\text{fees\_ann}_{i,t} \ge 0$):
  $$Y^{\text{val}}_{i, t} = \frac{\text{fees\_ann}_{i, t}}{\text{fdv}_{i, t}}, \qquad u^{\text{val}}_{i, t} = \ln\!\left(1 + \max(Y^{\text{val}}_{i, t}, 0)\right).$$
- Standardized cross-sectionally via §3.1. **Graceful degradation:** when `fundamentals_df is None`, returns an all-`NaN` DataFrame and is automatically zero-weighted in portfolio construction and flagged `available = False` in Fama-MacBeth attribution.

#### Factor 6: `net_supply_yield` (Negative Emission & Unlock Dilution Rate)
- Input: optional `emissions_df` (wide annualized dilution rate $d^{\text{ann}}_{i,t}$, mapping/MultiIndex `{"emissions_ann": ..., "circulating_supply": ...}` or `{"emission_rate": ..., "unlock_rate": ...}`, or tidy long-form table with causal `available_at`).
- Positive $d^{\text{ann}}_{i,t} > 0$ denotes net supply expansion/unlock dilution; negative $d^{\text{ann}}_{i,t} < 0$ denotes net burn/buyback deflation.
- Signed log-compressed negative dilution:
  $$u^{\text{sup}}_{i, t} = -\text{sign}(d^{\text{ann}}_{i, t})\,\ln\!\left(1 + |d^{\text{ann}}_{i, t}|\right).$$
- Standardized cross-sectionally via §3.1. **Graceful degradation:** when `emissions_df is None`, returns an all-`NaN` DataFrame and receives `0.0` effective weight.

---

### 3.3 Fama-MacBeth (1973) Cross-Sectional Factor Regression & Newey-West HAC (`run_fama_macbeth_attribution`)

Given factor panel dictionary $\{F^{(k)}\}_{k=1}^K$ and aligned forward returns $R^{\text{fwd}}_{i, t} = r_{i, t+1}$:

1. **Stage 1 (Cross-sectional OLS at every bar $t$):**
   Identify active factors $A_t$ having $\ge 2$ distinct finite cross-sectional values and eligible assets $E_t$ with finite $R^{\text{fwd}}_{i, t}$ and finite $F^{(k)}_{i, t}$ for all $k \in A_t$. Whenever $|E_t| \ge |A_t| + 2$, solve OLS via SVD least squares:
   $$R^{\text{fwd}}_{i, t} = \alpha_t + \sum_{k \in A_t} \lambda_{k, t} F^{(k)}_{i, t} + \varepsilon_{i, t}, \qquad i \in E_t,$$
   recording cross-sectional slopes $\hat{\lambda}_{k, t}$, intercept $\hat{\alpha}_t$, and $R^2_t$.
   Independently for each factor $k$, compute the cross-sectional **Spearman rank Information Coefficient**:
   $$\text{IC}_{k, t} = \text{Corr}\!\left(\text{rank}(F^{(k)}_{\cdot, t}),\; \text{rank}(R^{\text{fwd}}_{\cdot, t})\right)$$
   over all coins where both are finite ($\ge 3$ coins, non-zero variance).

2. **Stage 2 (Time-series factor premia, Sharpe, Newey-West HAC t-stat & ICIR):**
   For each factor $k$ with $T_k$ valid cross-sectional slope observations $\{\hat{\lambda}_{k, t}\}$:
   $$\bar{\lambda}_k = \frac{1}{T_k}\sum_{t=1}^{T_k} \hat{\lambda}_{k, t}, \qquad s_{\lambda, k} = \text{sd}_{\text{ddof}=1}(\hat{\lambda}_k), \qquad \text{Sharpe}_k = \frac{\bar{\lambda}_k}{s_{\lambda, k}}\sqrt{\text{periods\_per\_year}}.$$
   With $d_t = \hat{\lambda}_{k, t} - \bar{\lambda}_k$ and Bartlett kernel lag truncation $L = \min(\text{nw\_lags}, T_k - 1)$ (default `nw_lags = 5`):
   $$\hat{\gamma}_\ell = \frac{1}{T_k}\sum_{t=\ell}^{T_k - 1} d_t\, d_{t-\ell}, \qquad \hat{\Omega}_{\text{NW}, k} = \hat{\gamma}_0 + 2\sum_{\ell=1}^{L}\left(1 - \frac{\ell}{L+1}\right)\hat{\gamma}_\ell,$$
   $$\text{SE}_{\text{NW}}(\bar{\lambda}_k) = \sqrt{\frac{\max(\hat{\Omega}_{\text{NW}, k}, 0)}{T_k - 1}}, \qquad t_{\text{NW}, k} = \frac{\bar{\lambda}_k}{\text{SE}_{\text{NW}}(\bar{\lambda}_k)}, \qquad p_{\text{NW}, k} = 2\left(1 - \Phi(|t_{\text{NW}, k}|)\right).$$
   (Note: the finite-sample denominator $T_k - 1$ ensures $\text{SE}_{\text{NW}}$ matches the exact Student-$t$ standard error $s_{\lambda, k}/\sqrt{T_k}$ when `nw_lags = 0`.)
   From the Spearman IC series $\{\text{IC}_{k, t}\}$:
   $$\overline{\text{IC}}_k = \text{mean}(\text{IC}_k), \qquad \text{ICIR}_k = \frac{\overline{\text{IC}}_k}{\text{sd}_{\text{ddof}=1}(\text{IC}_k)}, \qquad \text{ICIR}^{\text{ann}}_k = \text{ICIR}_k \sqrt{\text{periods\_per\_year}},$$
   along with rolling IC diagnostics (`rolling_ic_window = 20`) and IC hit rate.

---

### 3.4 Constrained Portfolio Optimization & Turnover-Band Smoothing (`generate_multifactor_weights_causal`)

At each bar $t$:

1. **Composite score over available factors:** Given factor weights $\omega_k$ (default equal weight across factors), for each alive coin $i \in E_t$ with non-empty set of finite active factors $K_{i, t}$:
   $$S_{i, t} = \frac{\sum_{k \in K_{i, t}} \omega_k F^{(k)}_{i, t}}{\sum_{k \in K_{i, t}} |\omega_k|}.$$
   Absent optional factors (all-`NaN`) automatically carry `0.0` effective weight while active weights renormalize cleanly.
2. **Exact neutrality constraint basis $Q_t$:**
   - First orthonormal column: $q_0 = \mathbf{1}_M / \sqrt{M}$ (exact **dollar neutrality** $\mathbf{1}^\top w = 0$).
   - If `beta_neutral=True` and `prices_df` contains `btc_col`: compute strictly causal rolling BTC betas $\hat{\beta}_{E_t, t}$ over trailing returns $\le t$ (exact $\hat{\beta}_{\text{BTC}, t} = 1.0$, clipped to $[-3, 3]$, prior `1.0` during warmup). Orthogonalize $b_\perp = \hat{\beta}_{E_t, t} - (q_0^\top \hat{\beta}_{E_t, t}) q_0$; if $\|b_\perp\|_2 > 10^{-10}(\|\hat{\beta}\|_2 + 1)$, append $q_1 = b_\perp / \|b_\perp\|_2$ (exact **BTC-beta neutrality** $\hat{\beta}_t^\top w = 0$).
3. **Dykstra alternating projection onto feasible polytope $\mathcal{P}_t$:**
   Form initial subspace-projected vector $v = S_t - Q_t(Q_t^\top S_t)$ scaled to target gross $G_{\max}$ ($w^{(0)} = v \cdot G_{\max} / \|v\|_1$), then run Dykstra alternating projections between the linear subspace $\mathcal{A}_t = \{Q_t^\top w = 0\}$ and box $\mathcal{B} = \{\|w\|_\infty \le c_{\max}\}$, followed by an exact subspace polish $w \leftarrow w - Q_t(Q_t^\top w)$ and radial feasibility clamp:
   $$\lambda = \min\!\left(1,\; \frac{c_{\max}(1 - 10^{-14})}{\max_j |w_j|},\; \frac{G_{\max}(1 - 10^{-14})}{\|w\|_1}\right), \qquad w^*_t = \lambda w.$$
   Because radial scaling preserves $Q_t^\top(\lambda w) = 0$ identically, $w^*_t$ satisfies all four constraints on every bar:
   $$\left|\sum_j w_{t,j}\right| < 10^{-12}, \qquad \left|\sum_j \hat{\beta}_{t,j} w_{t,j}\right| < 10^{-11}, \qquad \max_j |w_{t,j}| \le c_{\max} \;(0.05), \qquad \sum_j |w_{t,j}| \le G_{\max} \;(2.0).$$
4. **Neutrality-preserving L1 turnover-band smoothing (`min_trade_delta = 0.004`):**
   - If $w^*_t = 0$ (exit / loss of universe): flatten immediately to $0$ (reductions never blocked).
   - If prior portfolio $w_{\text{prev}}$ is already feasible in $\mathcal{P}_t$ (including current-bar betas $\hat{\beta}_t$ and no delisted positions) and $\|w^*_t - w_{\text{prev}}\|_\infty < \text{min\_trade\_delta}$: hold $w_t = w_{\text{prev}}$ with **zero turnover**.
   - Otherwise, apply the optimal L1-cost soft-thresholding deadband step (Davis & Norman 1990):
     $$w^{\text{cand}}_j = w_{\text{prev}, j} + \text{sign}(w^*_{t,j} - w_{\text{prev}, j}) \cdot \max\!\left(0,\; |w^*_{t,j} - w_{\text{prev}, j}| - \text{min\_trade\_delta}\right),$$
     and project $w^{\text{cand}}$ onto $\mathcal{P}_t$ via the exact Dykstra projector (falling back to $w^*_t$ only if projection turnover ever exceeds direct turnover $\|w^*_t - w_{\text{prev}}\|_1$). This strictly reduces turnover while maintaining exact dollar neutrality, exact BTC-beta neutrality, per-coin caps, and gross caps on **every single bar**.

---

### 3.5 Execution Realism, Funding Settlement & Portfolio Metrics (`simulate_multifactor_portfolio`)

Per `docs/GROUND_TRUTH.md` §1.1 & §4 (note: Hyperliquid base-tier fees are unverified in `venue_profiles.py` and must be confirmed before live deployment):

- **Fee model:** Hyperliquid perp base tier `taker_fee_bp = 4.5` bp, `maker_fee_bp = 1.5` bp; blended fee $\text{fee\_bp} = (1 - m_{\text{maker}})\cdot 4.5 + m_{\text{maker}}\cdot 1.5$ (default `maker_ratio = 0.0`, conservative 100% IOC taker).
- **Slippage / half-spread (`GROUND_TRUTH.md` §1.1):** Causal trailing-volume top-10 coins pay `slippage_large_bp = 2.0` bp per side; smaller alts pay `slippage_alt_bp = 6.0` bp per side (using strictly lagged volume $\le t-1$). Scaled by `cost_mult` (`2.0` for double-cost stress).
- **Funding settlement (`GROUND_TRUTH.md` §1.1):** Hourly (1h bars) or daily-summed (1d bars) funding accrual $\text{funding\_pnl}_t = -\sum_j h_{t,j}\, f_{t,j}$ (long pays positive rate, short receives positive rate).
- **Causal delisting forced-close penalty:** If $h_{t,j} \ne 0$ and $P_{t,j}$ is missing or $\le 0$, charge `delist_penalty_bp = 100.0` bp on $|h_{t,j}|$ and flatten the coin.
- **Metrics & statistical scepticism (`GROUND_TRUTH.md` §5, §6.3):** Net & gross annualized Sharpe, Sortino, CAGR, Max Drawdown, Calmar, Profit Factor, Probabilistic Sharpe Ratio (PSR), firm-wide Deflated Sharpe Ratio (DSR against `REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`), turnover & exposure compliance diagnostics, Fama-MacBeth attribution table, and purged chronological walk-forward fold summary — all emitted in strict RFC-8259 JSON-safe primitives (`allow_nan=False`).

---

## 4. State Transitions, Failure Modes & Live Safety Notes (`GROUND_TRUTH.md` §0.3)

Although `crypto_factor_model.py` is strictly offline and executes zero orders, any future live runner consuming its pure target weights MUST enforce:

1. **Crash / disconnect invariants:** Atomic durable writes (`fsutil.write_durable`), deterministic `_cloid` per cycle/coin/leg, exchange reconciliation prior to sizing, and reductions never blocked by `HALT` or `OrderGate`.
2. **Missing / stale data degradation:** Missing optional tables (`funding_df`, `oi_df`, `fundamentals_df`, `emissions_df`) cleanly zero-weight without NaN propagation; insufficient live coins (`< min_assets`) or stale data (`> 48h`) safely degrade to flat (`0.0`).
3. **Partial-fill leg risk:** Rejected opening legs (`iocCancelRejected`, `perpMaxPositionRejected`, `oracleRejected`) must trigger net dollar and BTC-beta re-evaluation rather than blind retries of an unhedged book.

### Honest Strategy Failure Modes (Stated Pre-Run)

1. **Factor crowding & momentum crashes:** Cross-sectional momentum (`skip_momentum`) suffers sharp left-tail reversals after sudden V-shaped bear-market rallies, while carry (`carry_yield`) can suffer funding-flip squeezes during short-covering events.
2. **Fundamental & tokenomics data arrival latency / restatements:** On-chain fee dashboards (e.g., DeFiLlama/TokenTerminal) and unlock trackers can revise historical FDV/circulating supply or restate fee attribution retroactively; any backtest lacking point-in-time `available_at` stamps risks severe lookahead bias (`GROUND_TRUTH.md` §6.1).
3. **Small-cap liquidity & cost underestimation:** High-emission unlock tokens and high-beta alts often have thin Hyperliquid books where real crossing costs exceed `6.0 bp` during volatility spikes or unlock cliffs.
4. **Beta instability during regime breaks:** 60-day rolling BTC betas lag abrupt correlation spikes (when all altcoin betas jump toward 1.5–2.0 during macro liquidations), causing temporary ex-post BTC exposure even when ex-ante beta is exactly zero.
5. **Survivorship bias:** Evaluating on a retrospective list of today's active tokens artificially inflates low-vol and value premia by hiding delisted/collapsed protocols.

---

## 5. Pre-Registered Acceptance Bars, Controls & Kill Criteria (`GROUND_TRUTH.md` §5)

### Data Splits (Locked Before Any Real-Data Run)
- **Development set:** Strictly point-in-time Hyperliquid/Binance perpetuals universe prior to holdout boundary (e.g., through `2025-06-30` for HL bulk or `2024-12-31` for Binance archive).
- **Holdout set (opened ONCE only after development passes ALL bars):** Recorded via `apex/validation/holdout.open_once` prior to reading.

### Mandatory Controls
1. **Lookahead Shuffling Test (`GROUND_TRUTH.md` §0.6 / §6.5):** Scramble all prices, volumes, funding, OI, fundamentals, and emissions strictly after cutoff $t_0$; ALL 6 factor DataFrames AND target weights AND backtest bar records for $t \le t_0$ MUST match **bit-for-bit** (`np.testing.assert_array_equal`).
2. **Shuffled-Label / Cross-Sectionally Permuted Control:** Permuting factor scores across assets on each bar must yield mean net Sharpe $\le 0.0$ and mean Fama-MacBeth factor premia statistically indistinguishable from zero.

### Promotion Gates (ALL Required on Real Data)
- **Development bar:**
  - Net annualized Sharpe $> 0.75$ at baseline Hyperliquid taker + tiered slippage costs (`4.5 bp` taker + `2.0/6.0 bp` slippage).
  - Net Sharpe $> 0.0$ under **one-bar-late stress** (`signal_lag = 1`).
  - Net Sharpe $> 0.0$ under **double-cost stress** (`cost_mult = 2.0`).
  - Portfolio gates (`PORTFOLIO_GATES`): Profit Factor $> 1.2$, PSR $> 0.95$, firm-wide DSR $> 0.90$ (`REGISTRY_TRIALS`, `FIRM_SR_SD = 0.91`), max drawdown $< 25\%$, $\ge 100$ rebalanced trades.
  - Fama-MacBeth validation: at least 2 of the active factors show positive Newey-West $t$-stat $> 1.65$ on development data, and composite positive net Sharpe in $\ge 75\%$ of purged walk-forward folds.
- **Holdout bar (single opening):** Net Sharpe $> 0.50$, positive under both one-bar-late and double-cost stresses.

### Explicit Pre-Registration Kill Criteria (Immediate Retirement)
Retire the cluster without parameter-fishing re-runs if ANY of the following occur:
1. Any non-zero bit discrepancy on the lookahead shuffling test (integrity defect — block immediately).
2. Development net Sharpe $\le 0.75$, double-cost net Sharpe $\le 0.0$, or one-bar-late net Sharpe $\le 0.0$.
3. Firm-wide DSR $\le 0.90$ or single-opening holdout net Sharpe $\le 0.50$.
4. Forward paper shadow exhibits trailing 30-day realized slippage $> 2\times$ modelled slippage, drawdown $\ge 10\%$ (mainnet pilot hard stop), or realized net Sharpe $< 0.0$ over 60+ live paper days.
