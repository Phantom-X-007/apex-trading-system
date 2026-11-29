# Pre-Registration & Math Spec: Online Bayesian Changepoint Detection (BOCPD) + Adaptive Conformal Distribution-Free Sizing Engine (Wave 31-A)

- **Status:** DRAFT pre-registration specification & Wave 31-A Pure Lane A implementation (**NOT** merged into `docs/HL_EDGE.md` or `apex/trials.py`). Authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until the code owner reviews and merges this proposal.
- **Module:** [`apex/bocpd_conformal_engine.py`](../../apex/bocpd_conformal_engine.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `SCHEMA = "apex.bocpd_conformal.v1"`).
- **Test suite:** [`tests/test_bocpd_conformal_engine.py`](../../tests/test_bocpd_conformal_engine.py).
- **Protected boundaries:** Zero `apex.live.*` imports, zero external network calls, zero wallet/secret references, zero edits to Lane B files or protected registries. Output is strictly advisory; risk reductions, `HALT`, and `FLATTEN` are never blocked or attenuated.

---

## 1. Motivation & Core Mechanism

Standard rolling volatility and drawdown rules lag structural breaks by 10–30 bars and assume stationary Gaussian residuals. Wave 31-A pairs two orthogonal, zero-lookahead online engines:

1. **Exact Adams & MacKay (2007) Online Bayesian Changepoint Detection (BOCPD):** Computes the exact online posterior distribution $P(r_t \mid x_{1:t})$ over the current regime run length $r_t$ in log-space, detecting mean, volatility, and discrete event-intensity regime shifts within `<= 7` bars while keeping false alarms near zero on stationary series.
2. **Gibbs & Candès (2021) Adaptive Conformal Inference (ACI):** Maintains distribution-free finite-sample prediction intervals $[L_t, U_t]$ whose long-run empirical coverage converges provably to $1 - \alpha$ even under arbitrary distribution shifts, converting finite-sample interval expansion and clustered miscoverage into a bounded sizing multiplier $m_t \in [0.15, 1.00]$.

---

## 2. Mathematical Specification

### 2.1 Exact Adams & MacKay (2007) Run-Length Recursion

At step $t = 0$, $P(r_0 = 0) = 1$. Given normalized posterior $p_{t-1}(r) = P(r_{t-1} = r \mid x_{1:t-1})$ and hazard function $H(r) \in (0, 1)$, upon observing closed-bar value $x_t$:

1. **Predictive log-likelihood** for each active run length $r \in \{0, \dots, K_{t-1}\}$:
   $$\ell_t^{(r)} = \log P(x_t \mid r_{t-1} = r, x_t^{(r)}).$$
2. **Log joint probabilities** (log-sum-exp stabilized):
   $$\log \tilde{p}_t(r + 1) = \log p_{t-1}(r) + \ell_t^{(r)} + \log(1 - H(r)),$$
   $$\log \tilde{p}_t(0) = \operatorname{logsumexp}_{r=0}^{K_{t-1}} \Big(\log p_{t-1}(r) + \ell_t^{(r)} + \log H(r)\Big).$$
3. **Hazard functions (`HazardConfig`):**
   - Constant: $H(r) = 1 / \lambda$ ($\lambda > 1$).
   - Logistic: $H(r) = h_{\min} + (h_{\max} - h_{\min}) \cdot \sigma\big(k(r - r_0)\big)$, clamped strictly inside $[10^{-9}, 1 - 10^{-9}]$.
4. **Exact tail-mass preservation at `max_run_length` $= R$:**
   Once the posterior reaches $R + 1$ buckets ($r \in \{0, \dots, R\}$), bucket $R$ represents the saturated tail event $r_t \ge R$. Branches $r = R - 1 \to R$ and $r = R \to R$ merge via exact $\operatorname{logaddexp}$:
   $$\log \tilde{p}_t(R) = \operatorname{logaddexp}\big(\log \tilde{p}_t(R - 1 \to R),\; \log \tilde{p}_t(R \to R)\big),$$
   with posterior-weighted sufficient-statistic merging ($w_a + w_b = 1$, including the mixture variance term for NIG $\beta$). Zero probability mass is discarded before normalizing by $\log Z_t = \operatorname{logsumexp}_{r=0}^{R} \log \tilde{p}_t(r)$, so $\sum_{r=0}^{R} p_t(r) \equiv 1$.

### 2.2 Conjugate Predictive Models

1. **Continuous streams — Normal-Inverse-Gamma (`BOCPDDetector`):**
   Prior $(\mu_0, \kappa_0, \alpha_0, \beta_0)$ with $\kappa_0, \alpha_0, \beta_0 > 0$. Exact predictive distribution is Student-$t$ with $\nu_r = 2\alpha_r$, location $\mu_r$, and squared scale $s_r^2 = \frac{\beta_r(\kappa_r + 1)}{\alpha_r \kappa_r}$:
   $$\log p(x_t \mid \nu_r, \mu_r, s_r^2) = \ln\Gamma\!\left(\frac{\nu_r + 1}{2}\right) - \ln\Gamma\!\left(\frac{\nu_r}{2}\right) - \frac{1}{2}\ln(\nu_r \pi s_r^2) - \frac{\nu_r + 1}{2}\ln\!\left(1 + \frac{(x_t - \mu_r)^2}{\nu_r s_r^2}\right).$$
   Exact conjugate update:
   $$\kappa' = \kappa + 1, \quad \mu' = \mu + \frac{x_t - \mu}{\kappa'}, \quad \alpha' = \alpha + \frac{1}{2}, \quad \beta' = \beta + \frac{\kappa(x_t - \mu)^2}{2\kappa'}.$$
2. **Discrete event-intensity streams — Gamma-Poisson (`PoissonBOCPD`):**
   Prior $\lambda \sim \operatorname{Gamma}(a_0, b_0)$ ($a_0, b_0 > 0$), observations $k \in \mathbb{Z}_{\ge 0}$. Exact posterior predictive is Negative-Binomial:
   $$\log P(x_t = k \mid a_r, b_r) = \ln\Gamma(a_r + k) - \ln\Gamma(a_r) - \ln\Gamma(k + 1) - a_r \ln\!\left(1 + \frac{1}{b_r}\right) - k \ln(1 + b_r).$$
   Exact conjugate update: $a' = a + k$, $b' = b + 1$.

### 2.3 Posterior Summaries, Shock Score & 4-State FSM

- `run_length_map` $= \arg\max_r p_t(r)$, `expected_run_length` $= \sum_r r \cdot p_t(r)$.
- `changepoint_prob`: short-run posterior mass $P_{\text{cp}, t} = \sum_{r=0}^{\min(k_{\text{short}},\, t - 1,\, R)} p_t(r)$ (excludes the unbroken initial run $r_t = t$ during initial warmup $t \le k_{\text{short}}$; equals $P(r_t \le k_{\text{short}})$ for all $t > k_{\text{short}}$).
- `regime_shock_score` $\in [0, 1]$:
  $$S_t = \operatorname{clip}\!\left(0.60 \cdot P_{\text{cp}, t} + 0.25 \cdot \operatorname{clip}\!\left(1 - \frac{\mathbb{E}[r_t]}{\max(\mathbb{E}[r_{t-1}] + 1, 1)}, 0, 1\right) + 0.15 \cdot \left(1 - e^{-z_{\text{pred}, t}^2 / 8}\right),\; 0,\; 1\right),$$
  where $z_{\text{pred}, t} = |x_t - \hat{\mu}_{t|t-1}| / \max(\hat{\sigma}_{t|t-1}, 10^{-9})$ uses strictly causal $t-1$ mixture predictive moments.
- **4-state FSM (`regime_state`):**
  1. `CHANGEPOINT_TRIGGER`: $P_{\text{cp}, t} \ge 0.50$ or $S_t \ge 0.60$.
  2. `POST_SHOCK_STABILIZING`: not trigger, and a trigger occurred within the previous `stabilization_bars` (`10`) bars.
  3. `TRANSITION_WATCH`: not trigger/stabilizing, and ($P_{\text{cp}, t} \ge 0.20$ or $S_t \ge 0.30$).
  4. `STABLE`: otherwise.

### 2.4 Gibbs & Candès Adaptive Conformal Inference (`AdaptiveConformalSizer`)

Given target miscoverage $\alpha \in (0, 1)$ (default `0.10`), learning rate $\gamma \in (0, 1]$ (default `0.05`), rolling window $W$ (default `100`), causal prediction $\hat{y}_t$, and optional causal scale $\hat{\sigma}_t > 0$ (default `1`):

1. **Causal prediction interval** BEFORE seeing $y_t$:
   From sorted past nonconformity scores $s_{(1)} \le \dots \le s_{(n)}$:
   - If $n = 0$: $q_t = h_{\text{init}} / \hat{\sigma}_t$.
   - If $\alpha_t \ge 1$: $q_t = 0$.
   - If $0 < \alpha_t < 1$: $q_t = s_{(\min(n,\, \lceil (n + 1)(1 - \alpha_t) \rceil))}$.
   - If $\alpha_t \le 0$ (true ACI overshoot after consecutive misses): $q_t = \max(s_{(n)}, \epsilon) \cdot \exp\big(\min(10, 4(-\alpha_t)/\gamma)\big)$ (continuous at $\alpha_t = 0$, strictly finite for canonical JSON).
   - Half-width $h_t = q_t \hat{\sigma}_t$, interval $[L_t, U_t] = [\hat{y}_t - h_t,\; \hat{y}_t + h_t]$.
2. **Exact online update** after observing $y_t$:
   $$s_t = \frac{|y_t - \hat{y}_t|}{\hat{\sigma}_t}, \qquad \text{err}_t = \mathbf{1}[y_t \notin [L_t, U_t]], \qquad \alpha_{t+1} = \operatorname{clip}\!\big(\alpha_t + \gamma(\alpha - \text{err}_t),\; -\gamma,\; 1 + \gamma\big).$$
3. **Uncertainty ratio & bounded sizing multiplier:**
   Let $\alpha_{\text{saw}} = \alpha - \gamma(1 - \alpha)$ be the normal single-miss ACI sawtooth floor in a stationary regime.
   $$p_{\text{cov}, t} = 1 + 2 \cdot \frac{\max(0, \alpha_{\text{saw}} - \alpha_{t+1})}{\max(\gamma(1 - \alpha), 0.01)}, \qquad R_{\text{unc}, t} = \max\!\left(\frac{h_{\text{next}}}{h_{\text{base}}},\; p_{\text{cov}, t}\right),$$
   $$m_t = \operatorname{clip}\!\left(\frac{1}{\max(R_{\text{unc}, t}, 1)},\; 0.15,\; 1.00\right).$$
4. **Hard risk-reduction invariant (`apply_size_multiplier`):** Risk-reducing moves toward zero, explicit `HALT`, and explicit `FLATTEN` always execute at `1.0000x` (`blocked = False`); only risk-increasing exposure is scaled by $m_t \in [0.15, 1.00]$.

### 2.5 Multi-Stream Joint Early-Warning Fusion & Sleeve Guidance

Synchronized across 5 APEX telemetry streams (`APEX_STREAMS`):

| Stream | Model | Fusion Weight | Fixed Causal Prior |
|---|---|---|---|
| `btc_return` | NIG Student-$t$ | `0.25` | $\mu_0=0, \kappa_0=0.25, \alpha_0=1.5, \beta_0=0.0003375, \lambda=60$ |
| `funding_dispersion` | NIG Student-$t$ | `0.20` | $\mu_0=10, \kappa_0=0.25, \alpha_0=1.5, \beta_0=150, \lambda=60$ |
| `box_rate_stress_r2` | NIG Student-$t$ | `0.20` | $\mu_0=35, \kappa_0=0.25, \alpha_0=1.5, \beta_0=600, \lambda=80$ |
| `onchain_velocity_g2` | Gamma-Poisson | `0.15` | $a_0=1.5, b_0=1.0, \lambda=50$ |
| `liq_intensity_o2` | Gamma-Poisson | `0.20` | $a_0=1.0, b_0=1.0, \lambda=50$ |

- Stream composite stress: $e_i = \operatorname{clip}\big(0.65 S_i + 0.35 (1 - m_{\text{conf}, i}) / 0.85,\; 0,\; 1\big)$.
- Joint Early-Warning Index: $J_t = \operatorname{clip}\big(0.55 \sum_i w_i e_i + 0.35 \max_i e_i + \min(0.25, \frac{\max(0, n_{\text{alert}} - 1)}{4}\cdot 0.25),\; 0,\; 1\big)$.
- Per-sleeve sizing & stop-width guidance (`carry_sameday`, `weekend_fade`, `vol_premium`, `roc_reset`, `master_fund`):
  - Sleeve stress: $s_k = 0.65 \sum_i w_{k,i} e_i + 0.35 J_t$.
  - Size multiplier: $m_k = \operatorname{clip}\big(\min(\sum_i w_{k,i} m_{\text{conf}, i},\; 1 - 0.85 s_k),\; 0.15,\; 1.00\big)$.
  - Stop-width multiplier: $c_k = \operatorname{clip}\big(1 + 0.75 s_k + 0.25 \max(0, \sum_i w_{k,i} R_{\text{unc}, i} - 1),\; 1.00,\; 2.50\big)$.

---

## 3. Exact Constants Reference

| Constant | Value | Role |
|---|---|---|
| `SCHEMA` | `"apex.bocpd_conformal.v1"` | Canonical snapshot schema for `intel_aggregator` / Control Center `v21.12.0` |
| `PAPER_SHADOW_ONLY` / `LIVE_ORDER_CAPABLE` | `True` / `False` | Hard Lane A isolation markers |
| `MIN_SIZE_MULTIPLIER` / `MAX_SIZE_MULTIPLIER` | `Decimal("0.15")` / `Decimal("1.00")` | Risk-increasing sizing bounds |
| `MIN_STOP_WIDTH_MULTIPLIER` / `MAX_STOP_WIDTH_MULTIPLIER` | `Decimal("1.00")` / `Decimal("2.50")` | Causal stop-width adaptation bounds |
| `DEFAULT_MAX_AGE_MS` | `3_600_000` (1 hour) | Fail-closed staleness ceiling |
| `max_run_length` (default) | `250` | Exact tail-mass truncation horizon |
| `short_run_window` (default) | `5` | Short-run changepoint probability horizon $k_{\text{short}}$ |
| `watch_threshold` / `trigger_threshold` | `0.20` / `0.50` | Changepoint probability FSM thresholds |
| `shock_watch_threshold` / `shock_trigger_threshold` | `0.30` / `0.60` | Composite shock-score FSM thresholds |
| `stabilization_bars` | `10` | Post-shock settling window |
| `AdaptiveConformalConfig.alpha` / `gamma` / `window_size` | `0.10` / `0.05` / `100` | Default ACI 90% coverage & adaptation rate |

---

## 4. Registration Proposal (Awaits Owner Merge)

- **Advisory telemetry & risk-throttle role:** As a read-only early-warning monitor and risk-reduction overlay in `intel_aggregator` / Control Center `v21.12.0`, this module adds **0 return-seeking trials**.
- **Proposed trial increment if backtested as an active sizing/stop overlay on real data:** **+5 trials** (one per target sleeve: `carry_sameday`, `weekend_fade`, `vol_premium`, `roc_reset`, `master_fund`), to be registered by the owner in `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS = 320 -> 325`) before evaluating on holdout returns.
- **No modifications** were made to `docs/HL_EDGE.md` or `apex/trials.py` in this Lane A PR.

---

## 5. Synthetic & Real-Data Verification Notes

### 5.1 Synthetic Verification (Executed & Reproducible via `tests/test_bocpd_conformal_engine.py`)

Measured deterministically across seeded synthetic benchmarks:
- **NIG mean step-change** ($\mu: 0 \to 3.5, \sigma = 1$, 10 seeds): detection latency `1–2` bars (max `2 <= 7`).
- **NIG volatility step-change** ($\sigma: 1.0 \to 4.5$, 10 seeds): detection latency `1–7` bars (max `7 <= 7`).
- **Gamma-Poisson rate step-change** ($\lambda: 1.0 \to 6.5$, 10 seeds): detection latency `1–2` bars (max `2 <= 7`); downward shift ($\lambda: 8.0 \to 1.0$) also detected within `<= 7` bars.
- **Stationary false-alarm control** (2,000 bars): NIG $\mathcal{N}(0, 1)$ `8/2000` (`0.40%`); Gamma-Poisson($1.5$) `0/2000` (`0.00%`).
- **Exact posterior sum-to-1 with truncation** (`max_run_length = 20..25` over `130–180` bars): `sum(posterior_decimal()) == Decimal("1")` at every bar with positive preserved tail mass.
- **Adaptive Conformal coverage under mean + 4x vol shift** (150 calm + 300 shifted bars):
  - $\alpha = 0.10$ (target `90.0%`): overall `90.44%`, post-shift `91.00%`, shock `min_mult = 0.1500`.
  - $\alpha = 0.20$ (target `80.0%`): overall `80.67%`, post-shift `81.33%`, shock `min_mult = 0.1500`.
- **Causal lookahead-shuffling proof (`verify_bocpd_prefix_causality` + `apex.replay_harness.prove_causality`):** `passed = True` across single-stream NIG, single-stream Gamma-Poisson, and 5-stream `MultiStreamRegimeSentinel` under `truncate`, `shuffle`, `reverse`, `shock_spike`, and `invert` suffix perturbations.
- **Viewer-safety & `intel_aggregator` compatibility:** All 3 offline scenarios (`CALM_STATIONARY`, `SHOCK_TRANSITION`, `POST_SHOCK_RECOVERY`) pass `verify_bocpd_conformal_snapshot`, `is_viewer_safe_snapshot`, and `apex.intel_aggregator._validate_tree` with zero raw floats, zero URLs, zero `0x` addresses, and zero secret keys.

### 5.2 Real-Data Verification Plan (Not Yet Run in Isolated Worktree)

No real historical archive (`data/`) is present inside this isolated Lane A worktree; zero real-data performance claims are made here. When executed on the owner's machine with local `data/` and `state/` archives:

1. **Strict UTC closed-bar alignment (`docs/GROUND_TRUTH.md` §2):** Align all 5 streams on closed UTC bars (`open + bar_interval <= now_ms`):
   - `btc_return`: `data/live_hl/BTC_1h.parquet` (or `data/hl/d1/BTC.parquet` daily close-to-close simple returns).
   - `funding_dispersion`: cross-sectional std of annualized funding across HL/Binance perps (`data/funding/*.parquet`), normalized per venue interval (`rate * (24 / interval_h) * 365`).
   - `box_rate_stress_r2`: recorded `state/rates/usd_rate_map_*.jsonl` box-over-T-bill spread (bp).
   - `onchain_velocity_g2` & `liq_intensity_o2`: recorded G2/O2 event-count feeds (strictly `event_ts_ms <= bar_close_ts_ms`).
2. **Paired Control & Promotion Bar (`docs/GROUND_TRUTH.md` §6 & `apex/fund/benchmark_certifier.py`):**
   - Compare each sleeve with BOCPD + Conformal sizing/stop overlay against (a) the ungated sleeve and (b) 200 matched-exposure random throttle controls on purged walk-forward splits (dev vs single-touch holdout).
   - Require strict `prefix_sha256` invariance on real bars, reduced max drawdown / tail CVaR at matched or higher net Sharpe after realistic no-mid-fill HL fees (`4.5 bp` taker + slippage + hourly funding), positive at `2x` cost and `1-bar` execution lag, and DSR > `0.90` at the updated `REGISTRY_TRIALS`.
