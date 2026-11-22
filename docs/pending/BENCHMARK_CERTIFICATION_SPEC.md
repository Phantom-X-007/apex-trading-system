# APEX Wave 11 — Institutional Benchmark Certification, AUM Capacity Scaling & Multi-Stress Verification Engine Specification

- **Status:** Pending specification (offline pure-math certification module; zero live execution or order-path wiring).
- **Execution Guard:** `PAPER_SHADOW_ONLY` (certification & research evaluation only; zero network I/O, zero disk writes, zero signing, zero live order paths).
- **Owned Implementation:** `apex/fund/benchmark_certifier.py`
- **Owned Tests:** `tests/test_wave11_benchmark_certifier.py`
- **Ground-Truth References:** `docs/GROUND_TRUTH.md` (§0, §1.1, §2, §4, §5, §6), `docs/pending/PORTFOLIO_STRESS_VAR_SPEC.md`, `apex/backtest/metrics.py`, `apex/hl_edge.py`, `apex/trials.py`.

---

## 1. Purpose, Safety Boundaries & Conventions

### 1.1 Purpose
Institutional allocators, internal risk committees, and APEX promotion gates require a deterministic, fail-closed, tamper-evident certification engine that evaluates any single strategy or multi-sleeve stack across ten independent quantitative and operational pillars before it can progress from offline research toward shadow/paper or pilot readiness.

Passing an offline benchmark certificate **never authorizes live capital or order submission** (`docs/GROUND_TRUTH.md` §5). Every output carries `"execution_mode": "PAPER_SHADOW_ONLY"`, and all flagship stack previews in `build_benchmark_dashboard_payload()` are explicitly tagged `"OFFLINE_CERTIFICATION_PREVIEW"` with `"is_live_data": false` and `"live_claims": false`.

### 1.2 Implementation & Purity Constraints
- **Pure Python standard library only:** `__future__`, `math`, `statistics`, `decimal`, `hashlib`, `json`, `dataclasses`, `datetime`, `typing`. Zero third-party dependencies (`numpy`, `scipy`, `pandas`, etc. are not imported).
- **100% offline & deterministic:** Zero network calls, zero file I/O, zero `datetime.now()` reads inside core grading or certificate hashing (timestamps are passed explicitly via `as_of_utc` / `certified_at_utc` in ISO-8601 UTC format).
- **RFC-8259 strict JSON:** Every public output and dataclass `.to_dict()` / `.to_json()` serializes cleanly with `json.dumps(..., allow_nan=False, sort_keys=True)`. Negative zero (`-0.0`) is normalized to `0.0`.
- **Fail-closed input validation:** Any `NaN`, `±Inf`, boolean masquerading as number, empty return series, negative cost/turnover/ADV/AUM, or out-of-range probability immediately raises `ValueError`.
- **Exact decimal aggregation:** Weighted 10-pillar composite scoring and basis-point conversions use `decimal.Decimal` (`ROUND_HALF_EVEN`) to prevent floating-point drift across platforms.

### 1.3 Time, Return, Loss & Cost Conventions
- **Clock & bar convention (`GROUND_TRUTH.md` §2):** Naive UTC daily bars cut at `00:00 UTC`; bar labeled $t$ closes at $t + \Delta t$ and is usable only after close. Annualization factor for 24/7 crypto venues is $A = 365$ calendar days ($\sqrt{365}$ volatility scaling).
- **Returns:** Arithmetic simple period returns $r_t = (P_t - P_{t-1}) / P_{t-1}$ in fractional units (`-0.05` = `-5%`).
- **Loss convention:** Positive-loss convention $L_t = -r_t$. A positive VaR or CVaR denotes a fractional portfolio loss (e.g., $\text{CVaR}_{0.99} = 0.045$ denotes a 4.5% expected loss in the worst 1% tail).
- **Baseline Hyperliquid execution cost reference (`GROUND_TRUTH.md` §1.1):** Base perp taker fee `4.5` bp, maker `1.5` bp, top-10 slippage `2.0` bp, non-top-10 slippage `6.0` bp, half-spread `1.5` bp.
- **Turnover convention:** `annual_turnover` denotes annualized one-way traded notional divided by portfolio AUM; average daily one-way turnover fraction is $T_{\text{daily}} = \text{annual\_turnover} / A$.
- **Gross/Net consistency:** By default (`returns_are_net_of_base_costs = True`), input `returns` represent net returns after 1.0x baseline execution costs $c_{\text{base, bp}} = \text{base\_fee\_bp} + \text{half\_spread\_bp} + \text{base\_slippage\_bp}$. Reconstructed per-bar gross returns are:
  $$r_t^{\text{gross}} = \begin{cases} r_t + T_{\text{daily}} \cdot \frac{c_{\text{base, bp}}}{10\,000} & \text{if } \texttt{returns\_are\_net\_of\_base\_costs} = \text{True} \\ r_t & \text{if } \texttt{returns\_are\_net\_of\_base\_costs} = \text{False} \end{cases}$$
- **Finite ratio cap:** For ratios whose denominator can reach zero on zero-downside or zero-drawdown synthetic series (Calmar, Sortino, Omega, breakeven multipliers), strict RFC-8259 finiteness enforces a documented finite ceiling `MAX_FINITE_RATIO = 100.0` when the numerator is strictly positive and `0.0` (or `1.0` for Omega when gains and losses are both zero) otherwise.

---

## 2. Mathematical Specifications of Core Analytics Engines

### 2.1 AUM Capacity Scaling Curve (`compute_aum_capacity_curve`)
Evaluates strategy degradation across canonical institutional AUM tiers:
$$\mathcal{A} = \{\$100{,}000,\; \$1{,}000{,}000,\; \$10{,}000{,}000,\; \$50{,}000{,}000,\; \$250{,}000{,}000\}$$

Using the Almgren–Chriss / square-root market-impact law separating temporary impact ($Y_{\text{temp}}$, default `0.50`) and permanent impact ($Y_{\text{perm}}$, default `0.20`, combined dimensionless coefficient $Y = Y_{\text{temp}} + Y_{\text{perm}} = 0.70$):

1. **Daily one-way traded notional:**
   $$Q(\text{AUM}) = \text{AUM} \cdot \frac{\text{annual\_turnover}}{A}$$
2. **Participation of volume (POV):**
   $$\text{POV}(\text{AUM}) = \frac{Q(\text{AUM})}{\text{ADV}_{\text{eff}}}$$
   where $\text{ADV}_{\text{eff}} > 0$ is the strategy basket's effective aggregate daily USD volume.
3. **Square-root market impact (basis points):**
   With underlying traded-asset daily volatility $\sigma_{\text{daily}}$ (fractional, e.g. `0.04` = 4%/day = `400` bp/day):
   $$\text{temp\_impact\_bp}(\text{AUM}) = 10\,000 \cdot Y_{\text{temp}} \cdot \sigma_{\text{daily}} \cdot \sqrt{\frac{Q(\text{AUM})}{\text{ADV}_{\text{eff}}}}$$
   $$\text{perm\_impact\_bp}(\text{AUM}) = 10\,000 \cdot Y_{\text{perm}} \cdot \sigma_{\text{daily}} \cdot \sqrt{\frac{Q(\text{AUM})}{\text{ADV}_{\text{eff}}}}$$
   $$\text{impact\_bp}(\text{AUM}) = 10\,000 \cdot Y \cdot \sigma_{\text{daily}} \cdot \sqrt{\frac{Q(\text{AUM})}{\text{ADV}_{\text{eff}}}} + \text{half\_spread\_bp}$$
4. **Total one-way execution cost & annualized drag:**
   $$c_{\text{total, bp}}(\text{AUM}) = \text{base\_fee\_bp} + \text{impact\_bp}(\text{AUM})$$
   $$\text{drag}_{\text{ann}}(\text{AUM}) = \text{annual\_turnover} \cdot \frac{c_{\text{total, bp}}(\text{AUM})}{10\,000}$$
5. **Annualized alpha decay & net Sharpe decay:**
   Let $\mu_{\text{ann}}^{\text{gross}} = A \cdot \bar{r}^{\text{gross}}$, $\sigma_{\text{ann}} = s_r \sqrt{A}$ (sample standard deviation with `ddof = 1`), and define the zero-impact ($\text{AUM} \to 0^+$) net return and Sharpe after fixed fees and half-spread:
   $$\mu_0 = \mu_{\text{ann}}^{\text{gross}} - \text{annual\_turnover} \cdot \frac{\text{base\_fee\_bp} + \text{half\_spread\_bp}}{10\,000}, \qquad \text{SR}_0 = \frac{\mu_0}{\sigma_{\text{ann}}}$$
   Then at any $\text{AUM} > 0$:
   $$\text{alpha\_decay\_ann}(\text{AUM}) = \text{annual\_turnover} \cdot Y \cdot \sigma_{\text{daily}} \cdot \sqrt{\frac{Q(\text{AUM})}{\text{ADV}_{\text{eff}}}}$$
   $$\mu_{\text{net}}(\text{AUM}) = \mu_0 - \text{alpha\_decay\_ann}(\text{AUM})$$
   $$\text{SR}_{\text{net}}(\text{AUM}) = \frac{\mu_{\text{net}}(\text{AUM})}{\sigma_{\text{ann}}} = \text{SR}_0 - \text{sharpe\_decay}(\text{AUM})$$
   where $\text{sharpe\_decay}(\text{AUM}) = \text{alpha\_decay\_ann}(\text{AUM}) / \sigma_{\text{ann}}$.
6. **Closed-form Breakeven AUM ($\text{SR}_{\text{net}}(\text{AUM}^*) = \text{SR}_{\text{target}}$, default `1.0`):**
   - If $\sigma_{\text{ann}} \le 10^{-15}$ or $\text{SR}_0 \le \text{SR}_{\text{target}}$: $\text{AUM}^* = 0.0$.
   - If $\text{annual\_turnover} = 0$ or $Y = 0$ or $\sigma_{\text{daily}} = 0$: $\text{AUM}^*$ is capped at the finite capacity ceiling `MAX_CAPACITY_AUM_USD = 1e12`.
   - Otherwise:
     $$\text{AUM}^* = \frac{A \cdot \text{ADV}_{\text{eff}}}{\text{annual\_turnover}} \left(\frac{(\text{SR}_0 - \text{SR}_{\text{target}})\,\sigma_{\text{ann}}}{\text{annual\_turnover} \cdot Y \cdot \sigma_{\text{daily}}}\right)^2$$
   By construction, $\text{SR}_{\text{net}}(\text{AUM})$ is strictly monotonically decreasing in $\text{AUM}$ whenever $\text{annual\_turnover} > 0$, $Y > 0$, $\sigma_{\text{daily}} > 0$, and $\sigma_{\text{ann}} > 0$, and $\text{SR}_{\text{net}}(\text{AUM}^*) = \text{SR}_{\text{target}}$ identically.

### 2.2 Execution Cost Multiplier Stress (`run_cost_multiplier_stress`)
Evaluates net performance across cost shock multipliers $m \in \{1.0, 1.5, 2.0, 3.0\}$ applied to total realistic baseline execution costs $c_{\text{base, bp}} = \text{base\_fee\_bp} + \text{half\_spread\_bp} + \text{base\_slippage\_bp}$:
$$r_t^{(m)} = r_t^{\text{gross}} - m \cdot T_{\text{daily}} \cdot \frac{c_{\text{base, bp}}}{10\,000}$$
For each multiplier $m$, reports:
- `annual_cost_drag`: $m \cdot \text{annual\_turnover} \cdot c_{\text{base, bp}} / 10\,000$
- `annual_net_return`: $A \cdot \bar{r}^{(m)}$
- `cagr`: compounded annualized growth rate of $\{r_t^{(m)}\}$
- `net_sharpe`: annualized Sharpe of $\{r_t^{(m)}\}$
- `max_drawdown`: exact drawdown on the stressed equity path $\{E_t^{(m)}\}$
- `passes_positive_return`: `annual_net_return > 0.0`

**Exact Cost Breakeven Multiplier (`cost_breakeven_mult`):**
The multiplier $m_{\text{BE}}$ at which annualized arithmetic net return (and net Sharpe) reaches `0.0`:
$$m_{\text{BE}} = \begin{cases} 0.0 & \text{if } \mu_{\text{ann}}^{\text{gross}} \le 0 \\ \text{MAX\_FINITE\_RATIO} & \text{if } \mu_{\text{ann}}^{\text{gross}} > 0 \text{ and } \text{annual\_base\_cost} = 0 \\ \min\!\left(\text{MAX\_FINITE\_RATIO},\; \frac{\mu_{\text{ann}}^{\text{gross}}}{\text{annual\_base\_cost}}\right) & \text{otherwise} \end{cases}$$

### 2.3 Tail Risk & Drawdown Forensics (`compute_tail_metrics`)
Given finite chronological returns $r_0, \dots, r_{T-1}$ ($T \ge 1$) and losses $L_t = -r_t$ sorted as $L_{(1)} \le \dots \le L_{(T)}$:
- **Historical VaR ($\alpha \in \{0.95, 0.99\}$):** Linear empirical quantile at index $h = \alpha(T - 1)$, $k = \lfloor h \rfloor$, $f = h - k$:
  $$\text{VaR}_\alpha = (1 - f) L_{(k+1)} + f L_{(\min(k+2, T))}$$
- **Historical CVaR / Expected Shortfall ($\alpha \in \{0.95, 0.99\}$, Acerbi–Tasche 2002 exact integral):**
  $$\text{CVaR}_\alpha = \frac{\sum_{j=T-m+1}^{T} L_{(j)} + \delta \cdot L_{(T-m)}}{(1-\alpha)T}, \qquad m = \lfloor (1-\alpha)T \rfloor,\quad \delta = (1-\alpha)T - m$$
  Hard invariants satisfied for every finite sample: $\text{VaR}_{0.95} \le \text{CVaR}_{0.95}$, $\text{VaR}_{0.99} \le \text{CVaR}_{0.99}$, $\text{VaR}_{0.95} \le \text{VaR}_{0.99}$, and $\text{CVaR}_{0.95} \le \text{CVaR}_{0.99}$.
- **Equity path & drawdowns:** $E_0 = 1.0$, $E_t = \max(0.0, E_{t-1}(1 + r_{t-1}))$, $P_t = \max_{0 \le s \le t} E_s$, $d_t = (P_t - E_t)/P_t$ for $t = 1, \dots, T$.
  - **Max Drawdown:** $\text{MDD} = \max_{1 \le t \le T} d_t$.
  - **Max Drawdown Duration (bars):** Maximum consecutive count of bars with $E_t < P_t - 10^{-15}$ (including any open drawdown at $t = T$).
  - **Ulcer Index (percentage points):** $\text{UI} = \sqrt{\frac{1}{T}\sum_{t=1}^T (100\,d_t)^2}$.
- **Omega Ratio ($\tau = 0.0$):** $\Omega(0) = \frac{\sum \max(r_t, 0)}{\sum \max(-r_t, 0)}$.
- **Calmar Ratio:** $\text{CAGR} / \text{MDD}$ (with finite cap when $\text{MDD} = 0$ and $\text{CAGR} > 0$).
- **Sortino Ratio (annualized, MAR = `0.0`):** $\frac{\bar{r}}{\sqrt{\frac{1}{T}\sum \min(0, r_t)^2}}\sqrt{A}$.
- **Fisher bias-adjusted sample Skewness ($T \ge 3$) & Excess Kurtosis ($T \ge 4$):**
  $$g_3 = \frac{T}{(T-1)(T-2)}\sum_{t=1}^T \left(\frac{r_t - \bar{r}}{s}\right)^3, \qquad g_4^{\text{ex}} = \frac{T(T+1)}{(T-1)(T-2)(T-3)}\sum_{t=1}^T \left(\frac{r_t - \bar{r}}{s}\right)^4 - \frac{3(T-1)^2}{(T-2)(T-3)}$$

### 2.4 Probabilistic & Deflated Sharpe Ratio (Bailey & López de Prado 2012, 2014)
Using firm trial count $N$ (default `320`, matching `apex/trials.py`) and cross-trial annual Sharpe standard deviation $\sigma_{\text{SR, firm}} = 0.91$ (`apex/hl_edge.py` / `GROUND_TRUTH.md` §5), so $V[\text{SR}] = \sigma_{\text{SR, firm}}^2 / A$:
$$\text{SR}_0 = \sqrt{V[\text{SR}]}\left[(1 - \gamma)\Phi^{-1}\!\left(1 - \frac{1}{N}\right) + \gamma\Phi^{-1}\!\left(1 - \frac{1}{N e}\right)\right]$$
$$\text{PSR}(\text{SR}^*) = \Phi\!\left(\frac{(\widehat{\text{SR}} - \text{SR}^*)\sqrt{T-1}}{\sqrt{\max\!\left(1 - g_3 \widehat{\text{SR}} + \frac{(g_4^{\text{ex}} + 3) - 1}{4}\widehat{\text{SR}}^2,\; 10^{-12}\right)}}\right), \qquad \text{DSR} = \text{PSR}(\text{SR}_0)$$
where $\widehat{\text{SR}} = \bar{r}/s$ is the per-period sample Sharpe and $\gamma = 0.5772156649015329$.

### 2.5 Principal-Factor Effective Number of Bets (`compute_effective_num_bets`)
Given sleeve weight vector $w \in \mathbb{R}^K$ and symmetric PSD covariance matrix $\Sigma \in \mathbb{R}^{K \times K}$, form the weighted-sleeve P&L covariance matrix $M = \operatorname{diag}(w)\,\Sigma\,\operatorname{diag}(w) \succeq 0$ and eigendecompose $M = V \Lambda V^T$ via deterministic cyclic Jacobi rotations:
$$p_k = \frac{\max(\lambda_k, 0)}{\sum_{j=1}^K \max(\lambda_j, 0)}, \qquad \text{ENB} = \exp\!\left(-\sum_{k: p_k > 0} p_k \ln p_k\right) \in [1, K]$$
This formulation is strictly continuous, basis-invariant, sensitive to both portfolio weight concentration ($\text{ENB} = 1$ for single-sleeve allocation) and factor collinearity ($\text{ENB} = 1$ for rank-1 covariance), and equals $K$ identically for $K$ orthogonal equal-risk sleeves.

---

## 3. Ten-Pillar Institutional Certification Rubric

| # | Pillar ID | Pillar Name | Weight | Core Quantitative / Safety Criteria | Fail-Closed Gate Behavior |
|---|---|---|---:|---|---|
| 1 | `causal_integrity` | Causal Integrity | `12%` | Lookahead label-shuffling test, future-perturbation invariance, data arrival latency modeling, 1-day-late Sharpe survival | Lookahead or future-perturbation failure $\implies$ **HARD `FAIL`** (even if Sharpe $= 5.0$) |
| 2 | `execution_cost_resilience` | Execution Cost Resilience (1x/2x/3x) | `12%` | Net Sharpe under `1.0x`, `1.5x`, `2.0x`, `3.0x` fee+slippage shock; `cost_breakeven_mult`; no-mid-fills verification | `2.0x` cost net return $\le 0$ $\implies$ **HARD `FAIL`**; unverified no-mid-fills $\implies$ **`CONDITIONAL` cap** |
| 3 | `aum_capacity_scaling` | AUM Capacity Scaling ($100k–$250M) | `10%` | Almgren–Chriss square-root temporary+permanent impact across `$100k -> $250M`, `breakeven_aum_usd` ($\text{SR} < 1.0$), $10M POV check | `breakeven_aum_usd < $100k` $\implies$ **`CONDITIONAL` cap** |
| 4 | `tail_risk_drawdown` | Tail Risk CVaR 99% & Drawdown Duration | `10%` | Historical VaR/CVaR 95% & 99%, Max Drawdown, Max DD Duration (bars), Ulcer Index, Omega, Calmar, Sortino, Skew/Kurtosis | `max_drawdown >= 25%` (`PORTFOLIO_GATES`) $\implies$ **`CONDITIONAL` cap**; `>= 40%` $\implies$ **HARD `FAIL`** |
| 5 | `crisis_shock_survival` | 7-Crisis Shock Survival | `10%` | Survival & loss severity across all 7 canonical crises (`black_thursday_2020`, `may_2021_liquidation_crash`, `luna_ust_contagion_2022`, `ftx_venue_insolvency_2022`, `usdc_depeg_2023`, `yen_carry_shock_2024`, `hl_adl_cascade_2025`) | Incomplete 7-crisis coverage or 1 insolvency ($\ge 50\%$ loss) $\implies$ **`CONDITIONAL` cap**; $\ge 2$ insolvencies $\implies$ **HARD `FAIL`** |
| 6 | `factor_orthogonality_enb` | Factor Orthogonality / ENB | `8%` | Meucci Effective Number of Bets (ENB), max off-diagonal sleeve correlation, absolute BTC market beta | Informational / score-weighted (low ENB reduces composite score) |
| 7 | `dsr_pbo_discipline` | Deflated Sharpe & PBO Discipline | `12%` | Exact DSR ($N=320$, $\sigma_{\text{SR}}=0.91$), PBO, Purged K-Fold + Embargo, Holdout Sharpe ($\ge 0.5$), Trade Count ($\ge 100$) | **High-Sharpe-is-a-Bug rule:** Headline $\text{SR}_{1x} \ge 3.0$ without DSR $\ge 0.90$, PBO $\le 0.25$, 2x-cost $\text{SR} \ge 1.0$, purged CV & holdout $\ge 0.5$ $\implies$ 40-pt penalty + **`CONDITIONAL` cap** (or **HARD `FAIL`** if DSR $< 0.50$ or PBO $> 0.50$) |
| 8 | `oms_kill_switch_safety` | OMS Kill-Switch & Reconciliation Safety | `10%` | `PAPER_SHADOW_ONLY` boundary, verified no-unauthorized-live-path, idempotent `cloid`, journal-fill reconciliation, `HALT`/`FLATTEN` kill switches, reductions never blocked, paper/live separation | Unverified live-order path, non-`PAPER_SHADOW_ONLY` mode, missing kill switch, or blocked reductions $\implies$ **HARD `FAIL`** |
| 9 | `data_freshness_fail_closed` | Data Freshness / Fail-Closed Discipline | `8%` | Data age vs `48h` max (`GROUND_TRUTH.md` §2), clock skew vs `5s` limit, NaN/Inf rejection guard, closed-bar-only enforcement, schema hash verification | `data_age_hours > max_data_age_hours` $\implies$ **`CONDITIONAL` cap**; `> 2x max_data_age_hours` or missing NaN guard $\implies$ **HARD `FAIL`** |
| 10 | `cryptographic_auditability` | Cryptographic Auditability | `8%` | Hash-chain ledger verification, deterministic replay verification, strict RFC-8259 JSON verification, pre-run trial registry logging, SHA-256 tamper-evident certificate | Strict JSON violation $\implies$ **HARD `FAIL`** |

**Weight sum check:** $0.12 + 0.12 + 0.10 + 0.10 + 0.10 + 0.08 + 0.12 + 0.10 + 0.08 + 0.08 = 1.00$ exact.

### 3.1 Verdict & Grade Mapping
1. If any **HARD `FAIL`** gate triggers $\implies$ `verdict = "FAIL"`, `grade = "F"`.
2. Else if any **`CONDITIONAL` cap** triggers (including thin sample `< 30` bars) $\implies$ `verdict = "CONDITIONAL"`, grade capped at `"C+"`.
3. Else:
   - `composite_score >= 85.0` and all 10 pillars `>= 65.0` $\implies$ `"CERTIFIED_INSTITUTIONAL"` (`A+` $\ge 93$, `A` $\ge 88$, `A-` $\ge 85`).
   - `composite_score >= 75.0` and all 10 pillars `>= 55.0` $\implies$ `"CERTIFIED_PILOT"` (`B+` $\ge 80$, `B` $\ge 75`).
   - `composite_score >= 60.0` $\implies$ `"CONDITIONAL"` (`C+` $\ge 68$, `C` $\ge 60`).
   - `composite_score < 60.0` $\implies$ `"FAIL"` (`F`).

---

## 4. Cryptographic Certificate Canonicalization & Tamper Detection

Every `CertificationReport` carries a 64-character lowercase hexadecimal `certificate_sha256`:
```
canonical_bytes = json.dumps(
    {"domain": "APEX_WAVE11_BENCHMARK_CERT_V1", "payload": report_payload_without_hash},
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=True,
    allow_nan=False,
).encode("utf-8")
certificate_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
```
`verify_certificate_integrity(report)` independently recomputes the digest over the exact payload fields and returns `(True, "OK")` if and only if the recomputed digest matches `certificate_sha256` bit-for-bit. Modifying any score, verdict, metric, timestamp, capacity point, or stress result invalidates the certificate immediately.

---

## 5. Offline Dashboard Preview (`build_benchmark_dashboard_payload`)

`build_benchmark_dashboard_payload()` returns a UI-ready, strictly RFC-8259 JSON-serializable summary evaluating APEX's five flagship stack archetypes:
1. `hl_core`
2. `stack_core`
3. `stack_combo`
4. `apex_all_weather_superstack`
5. `apex_prime_v3`

All five evaluations run end-to-end through `certify_strategy_or_stack()` using deterministic SHA-256-seeded offline benchmark series and carry explicit `"mode": "OFFLINE_CERTIFICATION_PREVIEW"`, `"execution_guard": "PAPER_SHADOW_ONLY"`, `"is_live_data": False`, and `"live_claims": False` labels so no downstream consumer or UI can ever mistake offline benchmark certification previews for live real-money results.

---

## 6. Acceptance & Verification Checks (`tests/test_wave11_benchmark_certifier.py`)

1. **AST stdlib purity:** Verify `apex/fund/benchmark_certifier.py` imports exclusively from allowed Python stdlib modules (`__future__`, `math`, `statistics`, `decimal`, `hashlib`, `json`, `dataclasses`, `datetime`, `typing`), with zero network, disk-write, live-execution, signing, or third-party imports.
2. **Almgren–Chriss monotonic AUM capacity scaling:** Verify strict monotonicity of `impact_bp` (increasing), `alpha_decay_ann` (increasing), `net_sharpe` (decreasing) across `[$100k, $1M, $10M, $50M, $250M]`, and exact closed-form `breakeven_aum_usd` where evaluated `net_sharpe(breakeven_aum_usd) == 1.0`.
3. **1x/1.5x/2x/3x execution cost multiplier stress:** Verify monotonic degradation of net return and net Sharpe across multipliers and exact `cost_breakeven_mult` where net return equals `0.0`.
4. **Tail risk & drawdown invariants:** Verify `VaR_95 <= CVaR_95`, `VaR_99 <= CVaR_99`, `VaR_95 <= VaR_99`, `CVaR_95 <= CVaR_99`, exact drawdown duration bars, Ulcer Index, Omega, Calmar, Sortino, skewness/kurtosis, and zero-variance/short-series safety.
5. **Fail-closed gating:**
   - Lookahead shuffle failure forces hard `FAIL` even with synthetic Sharpe > 5.0.
   - `NaN` / `+Inf` / `-Inf` rejected immediately across inputs and metrics.
   - Unverified live-order path or non-`PAPER_SHADOW_ONLY` mode forces hard `FAIL`.
   - Negative 2x-cost return forces hard `FAIL` even with high 1x Sharpe.
   - Unproven high Sharpe ($\ge 3.0$ with low DSR or high PBO) triggers skepticism penalty and verdict cap.
   - Stale data beyond 48h triggers conditional cap / fail.
6. **SHA-256 certificate determinism & tamper detection:** Identical inputs produce identical 64-hex SHA-256 fingerprints across repeated calls; mutating any single field causes `verify_certificate_integrity()` to return `(False, ...)`.
7. **Dashboard payload honesty & RFC-8259 strict JSON:** All 5 flagship stacks present, tagged `OFFLINE_CERTIFICATION_PREVIEW` and `PAPER_SHADOW_ONLY`, zero fabricated live claims, and `json.dumps(payload, allow_nan=False)` succeeds cleanly.
8. **Static security audit:** `python -m apex.security_audit --root .` exits with 0 violations.
