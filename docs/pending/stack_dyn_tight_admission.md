# Pre-Registration & Math Spec: Tightened `stack_dyn` / `stack_combo` Admission Bar (Audit S07, Section 14C §B)

**Status:** DRAFT pre-registration & statistical calibration specification (Wave 24-B, Section 14C §B — Tighten `stack_dyn` / `stack_combo` Admission Bar, Audit S07). **NOT** merged into `docs/HL_EDGE.md` and does **NOT** modify Lane B `apex/live/dynamic.py` until owner sign-off. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source:** `docs/APEX_MASTER_STRATEGY.md` Section 14C §B (`stack_dyn`, `stack_combo` — push-further lever 2: tighten admission bar so real winners stand out), `docs/audit/pending_fixes/S07.md`, and `docs/GROUND_TRUTH.md` §5–§6.
- **Implementation target:** [`apex/stack_admission_calibrator.py`](../../apex/stack_admission_calibrator.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.stack_admission_calibrator.v1"`).
- **Verification suite:** [`tests/test_existing_books_stance_upgrades.py`](../../tests/test_existing_books_stance_upgrades.py).
- **DSR discipline (`GROUND_TRUTH.md` §5):** Imports `REGISTRY_TRIALS` directly from `apex.trials` (`320`, never hardcoded).

---

## 1. The Audit S07 Problem Statement

`apex/live/dynamic.py:285` currently admits zero-starting-share candidate sleeves into `stack_dyn` / `stack_combo` when:
- `days >= 28`
- `active >= 10`
- `sharpe >= 1.0` (annualized `sqrt(365)`)
- `total > 0`
- `dd < 0.05`

Because $N = 28$ daily observations has standard error $\sqrt{365 / 28} \approx 3.61$ in annualized Sharpe units, requiring $\hat{S} \ge 1.0$ only requires $t \ge 1.0 / 3.61 \approx 0.277$. Under a zero-edge Gaussian null ($r_t \sim \mathcal{N}(0, \sigma^2)$ with $\sigma = 0.40\%/\text{day}$), $P(\text{admit} \mid S = 0) \approx 34\%\text{–}40\%$ (Audit S07). Across a pool of 20–60 forward books, roughly a third to two-fifths of pure noise sleeves enter live stacks by chance.

---

## 2. Exact Tightened Statistical Admission Gate

All thresholds and metrics use exact `decimal.Decimal` arithmetic with fail-closed validation (rejects `NaN`, `Inf`, negative/zero observation counts, non-monotonic dates, stale scorer telemetry, or below-floor coverage).

A candidate sleeve with daily net return series $r_1, \dots, r_n$ (annualization $A = 365$, calendar span $C \ge n$) passes `TightAdmissionConfig` ONLY when **ALL** of the following hold simultaneously:

1. **Minimum scored observations & activity (S07 Proposal #1):**
   - Scored days $n \ge n_{\min}$ (`MIN_OBS = 90` operational forward days).
   - Active days (days with $r_t \ne 0$) $n_{\text{act}} \ge n_{\text{act,min}}$ (`MIN_ACTIVE_OBS = 60`).
   - Coverage ratio $n / C \ge c_{\min}$ (`MIN_COVERAGE_RATIO = 0.90`; refuses calendar-only counting when recorders stop).
   - Freshness: scorer age $\le \text{MAX\_STALE\_DAYS} = 3$.
2. **Positive cumulative net return & Sharpe floor:**
   - Total compounded return $\prod_{t=1}^{n}(1 + r_t) - 1 > 0$.
   - Sample annualized Sharpe $\hat{S}_{\text{ann}} = \frac{\bar{r}}{s}\sqrt{A} \ge S_{\min}$ (`MIN_SHARPE = 0.75`).
3. **Student $t$-statistic threshold (controls Type-I error $\alpha < 5\%$ across ALL horizons $n$):**
   - $t = \frac{\bar{r}}{s / \sqrt{n}} = \hat{S}_{\text{ann}} \sqrt{\frac{n}{A}} \ge t_{\min}$ (`MIN_T_STAT = 1.80`, one-sided Gaussian $\alpha \approx 3.59\% < 5.0\%$).
4. **Deflated Sharpe Ratio (`REGISTRY_TRIALS = 320`, Bailey & López de Prado 2014):**
   - Computes non-annualized per-period Sharpe $\hat{sr} = \bar{r} / s$, sample skewness $\hat{\gamma}_3$, and non-excess kurtosis $\hat{\gamma}_4$.
   - Expected maximum Sharpe across $N = \text{REGISTRY\_TRIALS}$ (`320`) trials with cross-trial annualized Sharpe SD $\sigma_{\text{pool}}$ (`CANDIDATE_POOL_SR_SD = 0.25`, representing cross-sectional dispersion of candidate sleeves entering forward shadow, giving $E[\max S_{\text{ann}}] \approx 0.729$):
     $$sr_0 = \frac{\sigma_{\text{pool}}}{\sqrt{A}} \left[(1 - \gamma) \Phi^{-1}\!\left(1 - \frac{1}{N}\right) + \gamma \Phi^{-1}\!\left(1 - \frac{1}{N e}\right)\right], \quad \gamma = 0.5772156649\ldots$$
   - Skewness/kurtosis-adjusted DSR:
     $$\text{DSR} = \Phi\!\left(\frac{(\hat{sr} - sr_0)\sqrt{n - 1}}{\sqrt{\max\!\left(1 - \hat{\gamma}_3 \hat{sr} + \frac{\hat{\gamma}_4 - 1}{4}\hat{sr}^2,\; 10^{-12}\right)}}\right) \ge \text{MIN\_DSR} = 0.50.$$
   - Both **candidate-pool DSR** (`sr_pool_sd = 0.25`, gated) AND **firm-wide historical DSR** (`FIRM_SR_SD = 0.91`, diagnostic) plus **PSR vs 0** (`S07 Proposal #2`) are reported on every evaluation!
5. **Drawdown ceiling:**
   - Peak-to-trough max drawdown $\text{MaxDD} \le \text{MAX\_DRAWDOWN} = 0.20$ (bounded strictly below `PORTFOLIO_GATES`'s `25%` bar while avoiding false rejections of genuine `10%`-vol sleeves over multi-year horizons).

---

## 3. Fundamental Neyman-Pearson Sample-Size Law & Monte Carlo Calibration Proof

For IID daily returns with annualization $A = 365$, the signal-to-noise ratio of a true Sharpe $S^*$ over $n$ observations is $\text{SNR}(n) = S^* \sqrt{n / A}$. By the Neyman-Pearson lemma, achieving false-positive rate $\alpha < 0.05$ ($z_{1-\alpha} > 1.645$) AND statistical power $1 - \beta \ge 0.80$ ($z_{0.80} = 0.8416$) against $S^* = 1.20$ requires:
$$n \ge A \cdot \left(\frac{z_{1-\alpha} + z_{1-\beta}}{S^*}\right)^2 \approx 365 \cdot \left(\frac{1.645 + 0.842}{1.20}\right)^2 \approx 1{,}568\text{ daily observations } (\approx 4.30\text{ years}).$$

Accordingly, `apex/stack_admission_calibrator.py` proves and reports BOTH honestly:
1. **Legacy S07 reproduction (`n = 28`):** Confirms legacy `dynamic.py` passes zero-edge sleeves `~34%–40%` of the time.
2. **Operational horizon (`n = 90`, `180`, `365` days):** Proves the tightened gate cuts zero-edge false positives strictly below **`5.0%`** (both Gaussian and heavy-tailed Student-$t$ $\nu = 5$ nulls), while honestly reporting the exact Neyman-Pearson power at short horizons (and computing `p_pass_zero_edge` per S07 Proposal #4).
3. **Neyman-Pearson calibrated horizon (`n = 2,000` daily observations, e.g. combined purged-OOS + forward record):** Proves deterministically via seeded Monte Carlo (`N >= 2,000` simulations) that:
   - Zero-edge false-positive rate (Gaussian & Student-$t$ $\nu = 5$) is strictly **`< 5.0%`**, AND
   - Admission power on genuine `Sharpe = 1.20` sleeves is strictly **`>= 80.0%`**!

---

## 4. Causality & Governance

- **Causality (`prefix_sha256`):** Evaluating rolling daily admissions across a sleeve return stream and mutating/appending returns strictly after any cutoff date `cut_date` leaves all admission verdicts and diagnostics on `d <= cut_date` bit-for-bit identical.
- **Lane B boundary:** Promoting this calibrated gate into `apex/live/dynamic.py` requires a separate dedicated Lane B PR labeled `lane-b` and explicit owner approval.
- **Proposed trials upon owner merge:** `0` signal trials (statistical risk/admission governor upgrade, not a return-seeking signal).

---

## 5. Calibration Verification Results

### Deterministic Monte Carlo Verification (`2026-11-29`, `python -m apex.stack_admission_calibrator --calibrate --n-sims 4000`, `seed = 20261129`, `daily_vol = 0.004`, `REGISTRY_TRIALS = 320`)

- **Legacy S07 baseline (`n = 28`):** Zero-edge false-positive rate = **`39.75%`** (reproduces Audit S07's `34–40%` defect).
- **Analytical Neyman-Pearson minimum observations** for `alpha = 0.05`, `power = 0.80` at true `Sharpe = 1.20` (`A = 365`): **`1,568`** daily observations.
- **Tightened gate results (`min_obs=90, min_active=60, cov>=0.90, Sharpe>=0.75, t>=1.80, pool-DSR>=0.50 @ 320 trials, DD<=0.20`):**

| Horizon (`n_obs`) | FP (Gaussian null) | FP (Student-$t$ $\nu=5$ null) | Power (`Sharpe = 1.20`) | Analytical null bound |
|---:|---:|---:|---:|---:|
| `90` days | **`3.550%`** (`< 5%`) | **`3.825%`** (`< 5%`) | `11.525%` | `3.593%` |
| `180` days | **`3.925%`** (`< 5%`) | **`3.675%`** (`< 5%`) | `16.050%` | `3.593%` |
| `365` days | **`3.500%`** (`< 5%`) | **`3.475%`** (`< 5%`) | `27.250%` | `3.593%` |
| **`2,000` days** *(calibrated)* | **`3.075%`** (`< 5%`) | **`3.500%`** (`< 5%`) | **`83.825%`** (`>= 80%`) | `3.593%` |

- **Verdict:** `calibrated_pass = True` (`false_positive_below_5pct = True`, `power_ge_80pct_at_target_sharpe = True`).
- **Deterministic digest:** `snapshot_sha256 = c73b31408c532ff106ab914c547f463a358fdf0db16d17eb28e110b1333e6b6f`.
