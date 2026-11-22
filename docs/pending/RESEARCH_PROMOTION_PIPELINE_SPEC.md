# APEX Institutional Research Gatekeeper & Automated Strategy Promotion Pipeline Specification

**Status:** Pending design & implementation specification (`docs/pending/`). Strictly read-only, offline, deterministic research gatekeeper. Does **not** edit `docs/HL_EDGE.md`, does **not** mutate `apex/trials.py` (`REGISTRY_TRIALS = 320` referenced read-only), does **not** open holdouts, does **not** auto-register strategies, and does **not** promote, arm, or route any order to testnet or mainnet.

- **Module:** `apex/validation/promotion_pipeline.py`
- **Tests:** `tests/test_promotion_pipeline.py`
- **Governing Contracts:** `docs/GROUND_TRUTH.md` §0 (System constitution & hard invariants), §1.1 (Venue cost conventions), §5 (Research discipline, `PORTFOLIO_GATES`, `REGISTRY_TRIALS`, `FIRM_SR_SD`), §6 (Quant engineering mandates).

---

## 0. Architectural & Operational Invariants

1. **Pure & Deterministic.** All gate functions are pure Python stdlib + NumPy + SciPy with zero disk writes, zero network calls, zero mutation of caller inputs, and explicit PRNG seeds (`np.random.default_rng(seed)`). Identical inputs produce bit-for-bit identical scorecards.
2. **Strict JSON Safety.** Every returned dictionary contains only finite JSON primitives (`bool`, `int`, `float`, `str`, `None`, `list`, `dict`), never `NaN`, `±Inf`, or NumPy scalar/array instances (`json.dumps(scorecard, allow_nan=False)` is guaranteed to succeed).
3. **Read-Only Trial Accounting.** The cumulative firm-wide trial count is read from `apex.trials.REGISTRY_TRIALS` (currently `320`) as a read-only default and is never modified by the pipeline.
4. **Honest Non-Promotion Boundary.** Clearing all statistical, causal, and execution gates yields `READY_FOR_SHADOW_REGISTRATION`, which is strictly an eligibility recommendation for human review (drafting `docs/pending/<name>.md`, merging into `docs/HL_EDGE.md`, and starting an un-funded paper/shadow forward run). No code path authorizes capital, arms live runners, or bypasses `apex/validation/holdout.open_once`.
5. **Time & Cost Conventions.** Default annualization is `periods_per_year = 365.0` (daily UTC close books per `docs/GROUND_TRUTH.md` §2 & §5). Default baseline all-in one-way cost is `base_cost_bp = 6.0` bp (Hyperliquid perp taker 4.5 bp + ~1.5–2 bp large-cap slippage per `docs/GROUND_TRUTH.md` §1.1).

---

## 1. Gate 1 — Lookahead Shuffling Gate (Causal Invariance)

**Function:** `run_lookahead_shuffling_gate(signal_fn, market_data, cutoffs=None, seed=42)`

### 1.1 Causal Invariance Contract
Let $X = (x_0, x_1, \dots, x_{T-1})$ be the chronological market dataset indexed by bar $t \in \{0, \dots, T-1\}$, and let $W = f(X) = (w_0, w_1, \dots, w_{T-1})$ be the signal or target weight sequence returned by pure function `signal_fn`.

For every interior cutoff index $t_0 \in \{0, \dots, T-2\}$:
1. Construct a perturbed copy $\tilde{X}^{(t_0)}$ that is **bit-for-bit identical** to $X$ on all bars $t \le t_0$ and **scrambled** on all bars strictly after $t_0$ ($t > t_0$, Python slice `[t0 + 1 :]`).
2. Evaluate $\tilde{W}^{(t_0)} = f(\tilde{X}^{(t_0)})$.
3. Assert **bit-for-bit causal invariance** on the inclusive prefix $t \le t_0$ (written $W_{[:t_0]} = \tilde{W}^{(t_0)}_{[:t_0]}$ in inclusive label notation, i.e., Python slice `[: t0 + 1]`):
   $$\forall t \in \{0, \dots, t_0\}: \quad w_t = \tilde{w}^{(t_0)}_t \quad \text{(with } \text{NaN} = \text{NaN} \text{ treated as equal for causal warm-up bars)}.$$

Any discrepancy at any index $t \le t_0$ — including a 1-ULP floating-point drift or a `NaN` vs. finite mismatch — fails the gate immediately and reports the exact earliest `first_mismatch_index`, `first_failing_cutoff`, and `max_abs_diff`.

### 1.2 Scrambling Operator (Order + Distribution Breaking)
A pure row permutation of $X_{[t_0+1:]}$ leaves order-invariant full-sample statistics (`mean`, `std`, `min`, `max`, quantiles, full-sample PCA) unchanged and would fail to catch global normalization lookahead. Therefore, for each cutoff $t_0$, the future tail $X_{[t_0+1:]}$ undergoes a two-stage deterministic transformation:
1. **Row Permutation:** Randomly permute rows along axis 0 (enforcing a non-identity permutation when tail length $\ge 2$). For mapping inputs (e.g., OHLC dicts), the same row permutation is shared across aligned keys.
2. **Distribution-Breaking Perturbation:**
   - If all finite values in the series are strictly positive (price/volume-like): multiply finite tail values by deterministic positive factors drawn from $[0.55, 1.75]$ bounded away from $1.0$ ($|u - 1| \ge 0.15$). This preserves strict positivity (preventing spurious domain errors in `log(price)`) and preserves `low <= open, close <= high` when standard OHLC keys are present.
   - Otherwise (returns, funding rates, spreads, signed features): apply multiplicative scaling in $[0.55, 1.65]$ plus non-zero additive jitter proportional to the series standard deviation.

Default cutoffs when `cutoffs=None` span $\{ \lfloor 0.25 T \rfloor, \lfloor 0.50 T \rfloor, \lfloor 0.75 T \rfloor \}$ deduplicated and bounded in $[0, T - 2]$.

---

## 2. Gate 2 — Deflated Sharpe Ratio (DSR, Bailey & López de Prado 2014)

**Function:** `deflated_sharpe_ratio(returns, n_trials, periods_per_year=365.0, *, sr_sd_annual=None, var_sr_trials=None)`

### 2.1 Sample Moments & Sharpe Estimators
Given finite return series $r_1, \dots, r_T$ ($T \ge 3$) with sample mean $\bar{r}$ and sample standard deviation $s_r = \sqrt{\frac{1}{T-1}\sum_{t=1}^T (r_t - \bar{r})^2}$:
- **Per-period Sharpe ratio:** $\widehat{SR}_{\text{per}} = \bar{r} / s_r$ (0 if $s_r = 0$).
- **Annualized raw Sharpe ratio:** $\widehat{SR}_{\text{ann}} = \widehat{SR}_{\text{per}} \cdot \sqrt{P}$, where $P = \text{periods\_per\_year}$.
- **Sample skewness:** $\gamma_3 = \frac{1}{T}\sum_{t=1}^T \left(\frac{r_t - \bar{r}}{\hat{\sigma}}\right)^3$.
- **Sample excess kurtosis:** $\kappa_{\text{ex}} = \gamma_4 - 3 = \frac{1}{T}\sum_{t=1}^T \left(\frac{r_t - \bar{r}}{\hat{\sigma}}\right)^4 - 3$.

### 2.2 Non-Normal Sharpe Standard Error
Using Lo (2002) / Mertens (2002) / Bailey & López de Prado (2012, 2014) in **per-period** units:
$$\sigma_{\widehat{SR}} = \sqrt{\frac{\max\!\left(1 - \gamma_3 \widehat{SR}_{\text{per}} + \frac{\kappa_{\text{ex}} + 2}{4} \widehat{SR}_{\text{per}}^2,\; 10^{-12}\right)}{T - 1}}$$
Note that $\frac{\kappa_{\text{ex}} + 2}{4} = \frac{\gamma_4 - 1}{4}$, matching `apex/backtest/metrics.py:53`. For profitable strategies ($\widehat{SR}_{\text{per}} > SR^*_{\text{per}}$), negative skewness ($\gamma_3 < 0$) and leptokurtic fat tails ($\kappa_{\text{ex}} > 0$) strictly inflate $\sigma_{\widehat{SR}}$ and strictly reduce DSR.

### 2.3 Expected Maximum Sharpe Hurdle ($SR^*$)
Let $N = N_{\text{trials}} \ge 1$ be the cumulative firm-wide trial count (defaulting read-only to `apex.trials.REGISTRY_TRIALS = 320`). Let $V[\widehat{SR}_{\text{per}}]$ be the cross-trial per-period Sharpe variance, defaulting to APEX's robust interquartile registry spread from `docs/GROUND_TRUTH.md` §5 (`FIRM_SR_SD = 0.91`):
$$V[\widehat{SR}_{\text{per}}] = \frac{\text{FIRM\_SR\_SD}^2}{P} = \frac{0.91^2}{P}$$

By the False Strategy Theorem (Bailey & López de Prado 2014), with Euler–Mascheroni constant $\gamma \approx 0.5772156649015329$ and standard normal quantile $\Phi^{-1}$:
$$SR^*_{\text{per}} = \begin{cases} 0, & N = 1 \\ \sqrt{V[\widehat{SR}_{\text{per}}]} \left[(1 - \gamma)\,\Phi^{-1}\!\left(1 - \frac{1}{N}\right) + \gamma\,\Phi^{-1}\!\left(1 - \frac{1}{N e}\right)\right], & N > 1 \end{cases}$$
$$SR^*_{\text{ann}} = SR^*_{\text{per}} \cdot \sqrt{P}$$

### 2.4 Probabilistic & Deflated Sharpe Probabilities
$$\text{PSR} = \Phi\!\left(\frac{\widehat{SR}_{\text{per}}}{\sigma_{\widehat{SR}}}\right) \in [0, 1], \qquad \text{DSR} = \Phi\!\left(\frac{\widehat{SR}_{\text{per}} - SR^*_{\text{per}}}{\sigma_{\widehat{SR}}}\right) \in [0, 1]$$
For $N = 1$, $SR^* = 0$ and $\text{DSR} = \text{PSR}$. As $N$ increases ($1 \to 10 \to 320$), $SR^*$ strictly increases and $\text{DSR}$ strictly decreases. Promotion requires `PSR >= 0.95` and `DSR >= 0.90` (`PORTFOLIO_GATES`, `docs/GROUND_TRUTH.md` §5).

---

## 3. Gate 3 — Combinatorial Purged Cross-Validation (CPCV) & PBO

**Function:** `cpcv_pbo(strategy_returns_matrix, n_splits=6, n_test_splits=2, purge_bars=2, embargo_bars=2)`

Given a finite $T \times M$ matrix $R$ of per-bar returns for $M \ge 2$ candidate strategy configurations:
1. Partition time indices $\{0, \dots, T-1\}$ into $S = \text{n\_splits}$ contiguous chronological blocks $B_0, \dots, B_{S-1}$.
2. Enumerate all $C = \binom{S}{k}$ combinations of $k = \text{n\_test\_splits}$ test blocks ($1 \le k < S$; default $\binom{6}{2} = 15$).
3. For each combination $c$ with test blocks $\mathcal{T}_c$:
   - Let $O_c = \bigcup_{g \in \mathcal{T}_c} B_g$ be the out-of-sample (OOS) index set.
   - For each block $B_g = [t_{\text{start}}, t_{\text{end}}]$ with $g \in \mathcal{T}_c$:
     - **Purge** `purge_bars` bars immediately **before** $t_{\text{start}}$: $[ \max(0, t_{\text{start}} - p),\, t_{\text{start}} - 1 ]$, preventing forward label overlap into the test fold.
     - **Embargo** `embargo_bars` bars immediately **after** $t_{\text{end}}$: $[ t_{\text{end}} + 1,\, \min(T - 1, t_{\text{end}} + e) ]$, preventing post-test serial-correlation leakage into training.
   - Let $I_c = \{0, \dots, T-1\} \setminus (O_c \cup \text{Purge}_c \cup \text{Embargo}_c)$ be the in-sample (IS) training set.
4. Compute per-period Sharpe vectors $\mathbf{s}^{\text{IS}}_c, \mathbf{s}^{\text{OOS}}_c \in \mathbb{R}^M$ over $I_c$ and $O_c$.
5. Let $m^*_c = \arg\max_m s^{\text{IS}}_{c, m}$ be the IS-selected candidate. Compute its OOS mid-rank and relative rank (Bailey et al. 2015):
   $$\text{rank}_c = \sum_{m=1}^{M} \mathbf{1}\!\left(s^{\text{OOS}}_{c, m} < s^{\text{OOS}}_{c, m^*_c}\right) + \frac{1}{2}\left(\sum_{m=1}^{M} \mathbf{1}\!\left(s^{\text{OOS}}_{c, m} = s^{\text{OOS}}_{c, m^*_c}\right) - 1\right)$$
   $$\omega_c = \frac{\text{rank}_c + 1}{M + 1} \in (0, 1), \qquad \lambda_c = \ln\!\left(\frac{\omega_c}{1 - \omega_c}\right) \in \mathbb{R}$$
6. Aggregate across all $C$ combinations:
   - **Probability of Backtest Overfitting:** $\text{PBO} = \frac{1}{C}\sum_{c=1}^{C} \mathbf{1}(\lambda_c \le 0) \in [0, 1]$.
   - **Logit Distribution Summary:** mean, median, std, min, max, and 10th/25th/75th/90th percentiles of $\{\lambda_c\}$.
   - **IS/OOS Rank Correlation:** mean cross-sectional Spearman rank correlation $\bar{\rho}_{\text{rank}} = \frac{1}{C}\sum_{c=1}^C \rho_{\text{Spearman}}(\mathbf{s}^{\text{IS}}_c, \mathbf{s}^{\text{OOS}}_c)$, plus winner IS-vs-OOS correlation and OLS degradation slope.

Thresholds:
- `PBO >= 0.50` $\implies$ **Hard `REJECT`** (overfitting dominates selection).
- `0.25 < PBO < 0.50` $\implies$ **`SANDBOX_ONLY`** (borderline overfitting risk).
- `PBO <= 0.25` $\implies$ **PASS** for shadow registration eligibility.

---

## 4. Gate 4 — Multiple-Testing Correction (BH-FDR, Holm-Bonferroni & Bonferroni)

**Functions:**
- `benjamini_hochberg_fdr(p_values, alpha=0.05)`
- `bonferroni_holm_correction(p_values, alpha=0.05)`

Given $m$ hypothesis test p-values $p_1, \dots, p_m \in [0, 1]$ sorted ascending as $p_{(1)} \le \dots \le p_{(m)}$ and significance level $\alpha \in (0, 1)$:

1. **Benjamini-Hochberg (1995) Step-Up FDR Control:**
   $$q_{(m)} = \min\!\left(1,\, p_{(m)}\right), \qquad q_{(k)} = \min\!\left(q_{(k+1)},\, \frac{m}{k}\,p_{(k)}\right) \quad (k = m-1, \dots, 1)$$
   Hypothesis $i$ is rejected iff $q_i \le \alpha$ (equivalently $k \le k^*$ where $k^* = \max\{k : p_{(k)} \le \frac{k}{m}\alpha\}$).
2. **Holm-Bonferroni (1979) Step-Down FWER Control:**
   $$p^{\text{Holm}}_{(1)} = \min\!\left(1,\, m\,p_{(1)}\right), \qquad p^{\text{Holm}}_{(k)} = \min\!\left(1,\, \max\!\left(p^{\text{Holm}}_{(k-1)},\, (m - k + 1)\,p_{(k)}\right)\right) \quad (k = 2, \dots, m)$$
   Hypothesis $i$ is rejected iff $p^{\text{Holm}}_i \le \alpha$.
3. **Bonferroni FWER Control:**
   $$p^{\text{Bonf}}_i = \min\!\left(1,\, m\,p_i\right), \qquad \text{reject iff } p^{\text{Bonf}}_i \le \alpha.$$

Ordering invariant: $q^{\text{BH}}_i \le p^{\text{Holm}}_i \le p^{\text{Bonf}}_i$ for every $i \in \{1, \dots, m\}$. Inside `evaluate_strategy_promotion`, one-sided Sharpe p-values $p = 1 - \text{PSR}$ are evaluated across the strategy and candidate family; BH-FDR rejection at $\alpha = 0.05$ is required for promotion, while Holm-Bonferroni and Bonferroni FWER diagnostics are reported alongside.

---

## 5. Gate 5 — Execution Realism & Stress Degradation Gate

**Function:** `execution_stress_gate(gross_returns, turnover, base_cost_bp=6.0, fee_mult=2.0, delay_bars=1, periods_per_year=365.0, *, slippage_bp=None, slippage_mult=None, delayed_gross_returns=None, positions=None, asset_returns=None, ...)`

Let $r^{\text{gross}}_t$ be per-bar gross returns and $\tau_t \ge 0$ be per-bar one-way traded notional turnover per unit equity.

### 5.1 Cost Model (Baseline vs. 2x Fees & 2x Slippage)
- Default combined mode (`slippage_bp=None`):
  $$c_{\text{base}} = \text{base\_cost\_bp} \times 10^{-4}, \qquad c_{\text{stress}} = (\text{base\_cost\_bp} \cdot \text{fee\_mult}) \times 10^{-4}$$
  At defaults (`base_cost_bp=6.0`, `fee_mult=2.0`), baseline all-in cost is `6.0 bp` and stressed cost is `12.0 bp` (2x fees + 2x slippage).
- Decomposed mode (when `slippage_bp` is supplied explicitly, with `slippage_mult` defaulting to `fee_mult`):
  $$c_{\text{base}} = (\text{base\_cost\_bp} + \text{slippage\_bp}) \times 10^{-4}, \qquad c_{\text{stress}} = (\text{base\_cost\_bp} \cdot \text{fee\_mult} + \text{slippage\_bp} \cdot \text{slippage\_mult}) \times 10^{-4}$$
- Net return streams:
  $$r^{\text{net}}_t = r^{\text{gross}}_t - c_{\text{base}}\,\tau_t, \qquad r^{\text{2x}}_t = r^{\text{gross}}_t - c_{\text{stress}}\,\tau_t$$

### 5.2 Delayed Execution Model (+`delay_bars` Delay)
1. **Exact Replay Mode** (when `delayed_gross_returns` or `(positions, asset_returns)` is supplied):
   - Given positions $W$ and asset returns $A$, $r^{\text{del,gross}}_t = \langle w_{t-d}, a_t \rangle$ for $t \ge d$ ($0$ for $t < d$) with costs aligned to the delayed trade schedule.
2. **Reduced-Form Turnover-Persistence Model** (when only `(gross_returns, turnover)` is supplied):
   - Cumulative turnover over the $d$-bar delay window: $U_{t,d} = \sum_{j=0}^{d-1} \tau_{\max(0, t-j)}$ (zero when $d = 0$).
   - Fresh-alpha exposure fraction delayed by $d$ bars:
     $$f_{t,d} = 1 - \exp\!\left(-\frac{U_{t,d}}{2}\right) \in [0, 1)$$
   - Empirical lag-$d$ gross return persistence $\hat{\rho}_d = \text{corr}(r^{\text{gross}}_{d:}, r^{\text{gross}}_{:-d}) \in [-1, 1]$ (0 if degenerate).
   - Because stale positions retain full portfolio risk $(r^{\text{gross}}_t - \bar{r}^{\text{gross}})$ while losing un-executed edge on the turned-over portion (modulated by persistence $\hat{\rho}_d$), for positive gross alpha $\bar{r}^{\text{gross}} > 0$:
     $$r^{\text{del,gross}}_t = \bar{r}^{\text{gross}} \left((1 - f_{t,d}) + f_{t,d}\,\hat{\rho}_d\right) + \left(r^{\text{gross}}_t - \bar{r}^{\text{gross}}\right)$$
     and $r^{\text{del,gross}}_t = r^{\text{gross}}_t$ when $\bar{r}^{\text{gross}} \le 0$ (delay never artificially improves a losing strategy).
   - Delayed net returns: $r^{\text{del,net}}_t = r^{\text{del,gross}}_t - c_{\text{base}}\,\tau_t$.
   - Combined stress returns (2x cost + delay): $r^{\text{comb}}_t = r^{\text{del,gross}}_t - c_{\text{stress}}\,\tau_t$.

### 5.3 Degradation Ratio & Survival Rule
Let $S_{\text{net}}, S_{\text{2x}}, S_{\text{del}}$ be the annualized Sharpe ratios of $r^{\text{net}}, r^{\text{2x}}, r^{\text{del,net}}$. When $S_{\text{net}} > 0$:
$$\text{cost\_degradation\_ratio} = 1 - \frac{S_{\text{2x}}}{S_{\text{net}}}, \qquad \text{delay\_degradation\_ratio} = 1 - \frac{S_{\text{del}}}{S_{\text{net}}}$$
$$\text{degradation\_ratio} = \max\!\left(\text{cost\_degradation\_ratio},\, \text{delay\_degradation\_ratio}\right)$$
(When $S_{\text{net}} \le 0$, `degradation_ratio = 1.0`.)

**Hard survival bar (`docs/GROUND_TRUTH.md` §5):** $S_{\text{net}} > 0$, $S_{\text{2x}} > 0$, and $S_{\text{del}} > 0$ strictly.

---

## 6. Gate 6 — Honest Verdict State Machine & Scorecard

**Functions:**
- `evaluate_strategy_promotion(name, gross_returns, turnover, signal_fn=None, market_data=None, n_trials=REGISTRY_TRIALS, candidate_matrix=None, config=None)`
- `render_scorecard_markdown(scorecard)`

### 6.1 Verdict State Machine

```mermaid
flowchart TD
    Start["Candidate Strategy Submission"] --> HardCheck{"Any Hard Disqualifier?<br/>Lookahead FAIL OR PBO >= 0.50<br/>OR Net/2x/Delay Sharpe <= 0<br/>OR Net PF <= 1.0 OR MDD >= 0.50"}
    HardCheck -- "Yes" --> Reject["REJECT<br/>Disqualified; fix causality,<br/>overfitting, or cost fragility"]
    HardCheck -- "No" --> SoftCheck{"All Promotion Bars Cleared?<br/>Lookahead audited & PASS,<br/>CPCV audited & PBO <= 0.25,<br/>Net SR >= 0.75, PSR >= 0.95, DSR >= 0.90,<br/>BH-FDR PASS, PF >= 1.20, MDD < 0.25,<br/>n_obs >= 60, degradation <= 0.85"}
    SoftCheck -- "No" --> Sandbox["SANDBOX_ONLY<br/>Survives basic sanity & stress,<br/>but incomplete evidence or<br/>unmet statistical bars"]
    SoftCheck -- "Yes" --> Ready["READY_FOR_SHADOW_REGISTRATION<br/>Eligible for human review to draft<br/>HL_EDGE registration & paper shadow.<br/>NEVER auto-registers or trades live."]
```

### 6.2 Decision Rules Table

| Precedence | Verdict | Trigger Conditions | Blocking Reason Category |
|---|---|---|---|
| 1 | `REJECT` | Lookahead gate failed; OR `PBO >= 0.50`; OR `baseline_net_sharpe <= 0`; OR `stress_cost_sharpe <= 0`; OR `delayed_net_sharpe <= 0`; OR `profit_factor <= 1.0`; OR `max_drawdown >= 0.50` | `hard_blockers` (non-empty) |
| 2 | `SANDBOX_ONLY` | Zero `hard_blockers`, AND any `soft_blockers`: lookahead gate not executed (when required); CPCV not executed (when required) or `0.25 < PBO < 0.50`; `n_obs < 60`; `baseline_net_sharpe < 0.75`; `PSR < 0.95`; `DSR < 0.90`; BH-FDR not rejected; `profit_factor < 1.2`; `max_drawdown >= 0.25`; `degradation_ratio > 0.85` | `soft_blockers` (non-empty) |
| 3 | `READY_FOR_SHADOW_REGISTRATION` | Zero `hard_blockers` AND zero `soft_blockers` | Empty (`blocking_reasons == []`) |

### 6.3 Scorecard JSON Contract & Markdown Renderer
`evaluate_strategy_promotion(...)` returns a strictly JSON-serializable dictionary containing:
- `schema_version`, `strategy_name`, `verdict`, `passed_all_gates`
- `blocking_reasons` (ordered human-readable list: hard blockers first, then soft blockers), `hard_blockers`, `soft_blockers`
- `governance`: `read_only=True`, `auto_registered=False`, `live_promotion_authorized=False`, `registry_trials_reference`, `n_trials_evaluated`, `next_required_human_action`
- `summary`: key scalar metrics (`n_obs`, `gross_sharpe`, `baseline_net_sharpe`, `stress_cost_sharpe`, `delayed_net_sharpe`, `psr`, `dsr`, `sr_star`, `pbo`, `bh_q_value`, `bh_rejected`, `profit_factor`, `max_drawdown`)
- `gates`: full per-gate payloads (`lookahead`, `dsr`, `cpcv_pbo`, `multiple_testing`, `execution_stress`, `sample_and_risk`)
- `config`: effective thresholds applied

`render_scorecard_markdown(scorecard)` converts the scorecard into a deterministic, human-readable Markdown report containing the governance banner, verdict summary, blocking reasons, gate-by-gate results table, and recommended next human step.

---

## 7. Acceptance Verification Matrix (`tests/test_promotion_pipeline.py`)

1. **Lookahead Gate:** Passes bit-for-bit on a strictly causal moving-average signal; fails and pinpoints `first_mismatch_index` on (a) centered/future-looking moving average, (b) 1-bar forward peek (`x[t+1]`), and (c) global full-sample z-score leak; does not mutate caller inputs.
2. **Deflated Sharpe Ratio:** Strictly decreases across `n_trials` $1 \to 10 \to 320$; matches `apex/backtest/metrics.py` formula; penalizes negative skewness and leptokurtic fat tails at identical mean/std; bounds output in `[0, 1]`.
3. **CPCV / PBO:** Produces `PBO < 0.25` and positive IS/OOS rank correlation when a true signal dominates noise candidates; produces `PBO > 0.50` when selecting across pure noise candidates; enforces exact purge + embargo gaps without overlap.
4. **Multiple-Testing Correction:** Matches exact hand-calculated BH step-up q-values (including backward monotonicity clamping) and rejection flags; verifies $q^{\text{BH}} \le p^{\text{Holm}} \le p^{\text{Bonf}}$ invariant.
5. **Execution Stress Gate:** Heavily penalizes high-turnover fragile strategies under 2x cost; catches +1-bar execution delay decay under both reduced-form turnover-persistence and exact position replay; preserves low-turnover persistent strategies.
6. **Verdict State Machine & Serialization:** Strictly outputs `REJECT` on lookahead failure OR high PBO OR negative 2x-cost Sharpe OR negative delayed Sharpe; outputs `SANDBOX_ONLY` when stress/causality pass but statistical/audit bars are incomplete; outputs `READY_FOR_SHADOW_REGISTRATION` ONLY when every bar passes; `json.dumps(..., allow_nan=False)` succeeds cleanly; `render_scorecard_markdown` renders complete, honest, read-only Markdown.
