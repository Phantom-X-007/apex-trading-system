# APEX Autonomous Quant Research Alpha-Factory & Strategy Graveyard Gatekeeper Specification

**Status:** Pending formal mathematical & engineering specification (`docs/pending/`). Strictly offline, deterministic, read-only with respect to APEX's live registry and trading estate. Does **not** modify `apex/trials.py` (`REGISTRY_TRIALS = 320` read-only), does **not** edit `docs/HL_EDGE.md`, does **not** open research holdouts (`apex/validation/holdout.open_once`), and does **not** sign, route, or authorize any live or testnet orders.

- **Implementation:** `apex/research/alpha_factory.py` *(Note: `apex/research.py` currently exists as a flat module in this checkout; to preserve zero edits to existing files during parallel branch development, `alpha_factory.py` uses only absolute imports and works identically via `importlib` file loading today and package import once wired.)*
- **Verification Suite:** `tests/test_alpha_factory.py`
- **Governing Contracts:** `docs/GROUND_TRUTH.md` §0 (System constitution & hard invariants), §1.1 (Hyperliquid fee/slippage/funding model), §2 (Bar open labels & closed-bar causal timing), §5 (Research discipline, `REGISTRY_TRIALS`, `FIRM_SR_SD`, `PORTFOLIO_GATES`), §6 (Quant engineering mandates).

---

## 0. Architectural Invariants & Causal Execution Core

### 0.1 Domain & Safety Guarantees
1. **Pure Signal Interface:** Every candidate alpha supplies a pure function `signal_fn(market_df, params)` returning a 1D target-position series of length $T$ aligned to `market_df.index`. The factory deep-copies `market_df` before every call so candidate code can never mutate caller data or leak state across audit runs.
2. **Zero Network / Zero Live Signing:** `alpha_factory.py` uses strictly Python stdlib + `numpy` + `pandas` + `scipy.stats` and read-only `apex.trials.REGISTRY_TRIALS`.
3. **Strict JSON Safety:** Every verdict, gate report, and registry summary converts cleanly via `json.dumps(..., allow_nan=False)` (finite Python `bool`, `int`, `float`, `str`, `None`, `list`, `dict` only).
4. **Honest Non-Authorization Boundary:** Clearing all 9 gates emits `PROMOTE_TO_PAPER`, which certifies eligibility for human review, formal registration in `docs/HL_EDGE.md`, and an unfunded paper/shadow forward trial. It **never** authorizes funded live capital.

### 0.2 Causal Bar-Level Return & Cost Convention (`GROUND_TRUTH.md §1.1, §2`)
Let `market_df` be indexed chronologically by bar open timestamp $t \in \{0, \dots, T-1\}$ with strictly positive closing prices $P_t > 0$ and optional per-bar funding rate $f_t$ (default $0.0$; sign convention: **a long pays $w_t f_t$ when $f_t > 0$**, a short receives).

1. **Asset Bar Returns:**
   $$R_0 = 0, \qquad R_t = \frac{P_t}{P_{t-1}} - 1 \quad (t = 1, \dots, T-1)$$
2. **Causal Position Realization (Base Lag $L = 1$ + Latency Shift $d \ge 0$):**
   Let raw candidate output be $s_t = \text{signal\_fn}(X, \theta)_t$. Replace warm-up `NaN` values with $0.0$ and clip to position cap $W_{\max}$ (default $1.0$):
   $$\text{pos}_t = \text{clip}(\tilde{s}_t, -W_{\max}, +W_{\max})$$
   Because bar $t$'s close is known only at the close of bar $t$, the position held during bar $t$'s return interval $(t-1 \to t)$ under additional latency $d \in \mathbb{Z}_{\ge 0}$ bars is:
   $$w^{(d)}_t = \begin{cases} \text{pos}_{t - L - d}, & t \ge L + d \\ 0, & t < L + d \end{cases}$$
   At $d = 0, L = 1$: a decision using data through bar $t-1$'s close earns bar $t$'s return and funding (`GROUND_TRUTH.md §2`).
3. **One-Way Turnover:**
   $$\tau^{(d)}_t = \left| w^{(d)}_t - w^{(d)}_{t-1} \right|, \qquad w^{(d)}_{-1} = 0$$
4. **Execution Cost & Funding Drag at Cost Multiplier $m \ge 0$:**
   - Blended one-way fee (default Hyperliquid perp base tier: `taker_fee_bp = 4.5`, `maker_fee_bp = 1.5`, `maker_fill_ratio = 0.0` conservative taker assumption):
     $$c_{\text{fee}} = \left(f_{\text{maker}} \cdot \text{maker\_fee\_bp} + (1 - f_{\text{maker}}) \cdot \text{taker\_fee\_bp}\right) \times 10^{-4}$$
   - Half-spread / slippage (default `half_spread_bp = 2.0` bp, Hyperliquid large-cap slippage):
     $$c_{\text{spread}} = \text{half\_spread\_bp} \times 10^{-4}, \qquad c_{\text{base}} = c_{\text{spread}} + c_{\text{fee}}$$
   - Funding split into positive carry gain vs. adverse funding cost (so stress multipliers $m > 1$ **never** manufacture phantom profit on carry strategies):
     $$F_t = -w^{(d)}_t f_t, \qquad F^{\text{gain}}_t = \max(0, F_t), \qquad F^{\text{cost}}_t = \max(0, -F_t)$$
   - Gross return + carry gain and total unit cost drag:
     $$g^{(d)}_t = w^{(d)}_t R_t + F^{\text{gain}}_t, \qquad D^{(d)}_t = c_{\text{base}} \tau^{(d)}_t + F^{\text{cost}}_t \ge 0$$
   - Net bar return at cost multiplier $m$:
     $$r^{\text{net}}_t(d, m) = g^{(d)}_t - m \cdot D^{(d)}_t$$
5. **Annualized Sharpe Ratio** (default $P = 365.0$ for 24/7 crypto daily UTC close bars):
   $$\widehat{SR}_{\text{per}}(r) = \frac{\bar{r}}{s_r}, \qquad \widehat{SR}_{\text{ann}}(r) = \widehat{SR}_{\text{per}}(r)\sqrt{P}$$
   where $s_r = \sqrt{\frac{1}{T-1}\sum_{t=0}^{T-1}(r_t - \bar{r})^2}$ (returning $0.0$ if $s_r \le 10^{-15}$).

---

## 1. Gate 1 — Lookahead Shuffling Invariance Gate (`lookahead_invariance`)

Enforces `docs/GROUND_TRUTH.md §0.2` and `§6.5`.

### 1.1 Determinism & Multi-Cut Future Scrambling
1. **Determinism Audit:** Evaluate $s^{(1)} = f(X, \theta)$ and $s^{(2)} = f(X, \theta)$ on identical deep copies of $X$. Require exact bit-for-bit equality (`NaN == NaN`, zero finite diff).
2. **Audit Cut Set:** Combine structured interior cuts $\{\lfloor 0.25 T \rfloor, \lfloor 0.50 T \rfloor, \lfloor 0.75 T \rfloor\}$ with $K_{\text{rand}} = 3$ deterministic random interior cuts drawn from $[ \max(1, \lfloor 0.15 T \rfloor),\; \min(T - 2, \lfloor 0.85 T \rfloor) ]$ using `np.random.default_rng(seed)`, deduplicated and sorted.
3. **Order + Distribution-Breaking Future Scrambler:** For each cut $t_{\text{cut}}$:
   - Rows $0 \dots t_{\text{cut}}$ (`iloc[:t_cut + 1]`) are preserved **bit-for-bit** in exact dtype and index.
   - Rows strictly after $t_{\text{cut}}$ (`iloc[t_cut + 1:]`) undergo:
     - A shared non-identity row permutation $\pi$.
     - Column-type-aware value perturbation:
       - OHLC price columns (`open, high, low, close, o, h, l, c`): multiplied by a shared positive per-row factor $u_t \in [0.55, 1.75]$ with $|u_t - 1| \ge 0.15$, preserving $0 < \text{low}_t \le \text{open}_t, \text{close}_t \le \text{high}_t$ while breaking full-sample mean/std/quantile invariance.
       - Other strictly positive columns (`volume`, `oi`): independent positive factors $u_t \in [0.55, 1.75]$, $|u_t - 1| \ge 0.15$.
       - Signed columns (`funding_rate`, returns, signed features): multiplicative scaling in $[0.55, 1.65]$ plus non-zero additive shift proportional to column standard deviation.

### 1.2 Pass Criterion & Hard Disqualifier
For every tested $t_{\text{cut}}$:
$$\max_{0 \le t \le t_{\text{cut}}} \left| s_{\text{orig}}(t) - s_{\text{scram}}^{(t_{\text{cut}})}(t) \right| = 0.0 \quad \text{and} \quad \mathbf{1}(\text{NaN}(s_{\text{orig}}(t))) = \mathbf{1}(\text{NaN}(s_{\text{scram}}^{(t_{\text{cut}})}(t)))$$
Any non-zero difference (even 1 ULP), any `NaN` vs. finite mismatch, or any non-determinism **immediately FAILS Gate 1** and routes the candidate unconditionally to **`GRAVEYARD`**.

---

## 2. Gate 2 — Causal Arrival-Latency Stress Gate (`arrival_latency`)

Enforces `docs/GROUND_TRUTH.md §5` and `§6.1` (arrival latency realism).

### 2.1 Discrete Bar-Lag Grid & Millisecond Arrival-Delay Grid
1. **Discrete Bar Lags:** Evaluate $d \in \{0, 1, 2, 5\}$ bars via exact causal position replay $w^{(d)}_t = \text{pos}_{t - L - d}$ at baseline cost ($m = 1.0$), producing annualized net Sharpes $S_{\text{bar}}(d)$.
2. **Millisecond Arrival Delays:** Evaluate $\Delta\tau \in \{0\text{ ms}, 50\text{ ms}, 250\text{ ms}, 1000\text{ ms}\}$ given bar duration $B_{\text{ms}}$ (inferred from median index step of `DatetimeIndex`, or `config.bar_duration_ms`, default $86{,}400{,}000\text{ ms}$):
   - Fractional bar shift $\phi(\Delta\tau) = \Delta\tau / B_{\text{ms}}$, with $k = \lfloor \phi \rfloor$, $\alpha = \phi - k \in [0, 1)$, yielding interpolated delayed position $w^{(\phi)}_t = (1 - \alpha) w^{(k)}_t + \alpha w^{(k+1)}_t$.
   - Microstructure adverse-selection drag on fresh turnover $\tau^{(\phi)}_t$:
     $$\text{adv\_slip}_t(\Delta\tau) = \kappa_{\text{ms}} \cdot \sigma_R \cdot \sqrt{\frac{\Delta\tau}{1000.0}} \cdot \tau^{(\phi)}_t$$
     where $\sigma_R$ is the sample per-bar asset return volatility and $\kappa_{\text{ms}} = 0.02$ by default. At $\Delta\tau = 0\text{ ms}$, $S_{\text{ms}}(0\text{ ms}) = S_{\text{bar}}(0)$ identically.

### 2.2 Alpha Half-Life & Sharpe Decay Elasticity
- **Alpha Half-Life ($h_{1/2}$ in bars):**
  If $S_{\text{bar}}(0) \le 0$, $h_{1/2} = 0.0$. Otherwise, find the earliest interval $[d_i, d_{i+1}]$ where $S_{\text{bar}}(d_i) \ge 0.5 S_{\text{bar}}(0) > S_{\text{bar}}(d_{i+1})$ and interpolate linearly:
  $$h_{1/2} = d_i + (d_{i+1} - d_i)\frac{S_{\text{bar}}(d_i) - 0.5\,S_{\text{bar}}(0)}{S_{\text{bar}}(d_i) - S_{\text{bar}}(d_{i+1})}$$
  If $S_{\text{bar}}(d_{\max}) \ge 0.5 S_{\text{bar}}(0)$, fit exponential decay $\lambda = \max\!\left(\frac{\ln(S_{\text{bar}}(0)/S_{\text{bar}}(d_{\max}))}{d_{\max}}, 0\right)$ and set $h_{1/2} = \min(\ln 2 / \lambda, 100.0)$ (or $100.0$ if $\lambda \le 10^{-6}$).
- **Sharpe Decay Elasticity ($\varepsilon_{\text{latency}}$):**
  $$\varepsilon_{\text{latency}} = \begin{cases} \dfrac{S_{\text{bar}}(0) - S_{\text{bar}}(1)}{S_{\text{bar}}(0)}, & S_{\text{bar}}(0) > 0 \\ 1.0, & S_{\text{bar}}(0) \le 0 \end{cases}$$

### 2.3 Pass & Graveyard Criteria
- **PASS:** $S_{\text{bar}}(0) > 0$, $S_{\text{bar}}(1) > 0$, $S_{\text{ms}}(1000\text{ ms}) > 0$, $h_{1/2} \ge 1.0$ bars, and $\varepsilon_{\text{latency}} \le 0.60$.
- **GRAVEYARD trigger:** $S_{\text{bar}}(0) \le 0$, $S_{\text{bar}}(1) \le 0$, $S_{\text{ms}}(1000\text{ ms}) \le 0$, or $h_{1/2} < 0.5$ bars.

---

## 3. Gate 3 — Execution Realism & Cost-Elasticity Stress Gate (`cost_elasticity`)

Enforces `docs/GROUND_TRUTH.md §1.1, §5, §6.2`.

### 3.1 Multiplier Sweep & Exact Closed-Form Breakeven Cost Multiplier
Evaluate $m \in \{1.0\times, 1.5\times, 2.0\times, 3.0\times\}$ across spread + taker/maker fee + adverse funding drag using $r^{\text{net}}_t(0, m) = g_t - m D_t$ ($D_t \ge 0$).

Because $\sigma(r^{\text{net}}(0, m)) > 0$ for any non-degenerate stream, annualized net Sharpe crosses zero at the exact point where mean net return crosses zero:
$$\bar{r}^{\text{net}}(m) = \bar{g} - m \bar{D} = 0 \implies m_{\text{breakeven}} = \begin{cases} 0.0, & \bar{g} \le 0 \\ 100.0\text{ (capped)}, & \bar{g} > 0 \text{ and } \bar{D} \le 10^{-15} \\ \min(\bar{g} / \bar{D},\; 100.0), & \bar{g} > 0 \text{ and } \bar{D} > 10^{-15} \end{cases}$$
Cost elasticity of Sharpe is $\varepsilon_{\text{cost}} = (S(1.0\times) - S(2.0\times)) / S(1.0\times)$ for $S(1.0\times) > 0$ (else $1.0$).

### 3.2 Pass & Graveyard Criteria
- **PASS:** $S(1.0\times) \ge 0.75$ (`DEV_SHARPE`), $S(2.0\times) > 0.0$, `cost_breakeven_x >= 2.0`, `profit_factor(1.0x) >= 1.20`, and `max_drawdown(1.0x) < 0.25`.
- **GRAVEYARD trigger:** $S(1.0\times) \le 0.0$, $S(2.0\times) \le 0.0$, `cost_breakeven_x < 1.5`, `profit_factor <= 1.0`, or `max_drawdown >= 0.50`.

---

## 4. Gate 4 — Purged Walk-Forward & CPCV / PBO Gate (`cpcv_pbo`)

Enforces `docs/GROUND_TRUTH.md §5` and `§6.3`.

### 4.1 Purged Expanding Walk-Forward Validation
Partition the evaluation span $[t_0, T-1]$ (starting at $t_0 = \lfloor 0.30 T \rfloor$) into $F = 5$ chronological test folds. For each fold $[a_k, b_k]$, purge $p = 5$ bars immediately preceding $a_k$ from training so no label overlaps the test start, and evaluate both IS and OOS annualized net Sharpe, walk-forward efficiency $\overline{S_{\text{OOS}}} / \overline{S_{\text{IS}}}$, and positive OOS fold fraction.

### 4.2 Combinatorial Purged Cross-Validation (CPCV) & PBO
Given a $T \times M$ matrix $R$ of candidate net return streams ($M \ge 2$; supplied explicitly for grid/family searches, or constructed deterministically from the candidate plus $M-1$ block-Rademacher null controls preserving volatility and autocorrelation):
1. Partition $\{0, \dots, T-1\}$ into $S = 6$ contiguous blocks $B_0, \dots, B_{S-1}$ and enumerate all $C = \binom{S}{K}$ test assignments ($K = 2 \implies C = 15$).
2. For each test combination $\mathcal{T}_c$:
   - Test indices: $O_c = \bigcup_{g \in \mathcal{T}_c} B_g$.
   - Purge $[t_{\text{start}}(B_g) - p,\; t_{\text{start}}(B_g))$ before every test block $B_g$.
   - Embargo $(t_{\text{end}}(B_g),\; t_{\text{end}}(B_g) + e]$ after every test block $B_g$ (default $p = 5, e = 5$).
   - Training indices: $I_c = \{0, \dots, T-1\} \setminus (O_c \cup \text{Purge}_c \cup \text{Embargo}_c)$.
3. Compute per-period Sharpe vectors $\mathbf{s}^{\text{IS}}_c, \mathbf{s}^{\text{OOS}}_c \in \mathbb{R}^M$, select IS winner $m^*_c = \arg\max_m s^{\text{IS}}_{c,m}$, and compute its OOS relative rank & logit (Bailey et al. 2015):
   $$\text{rank}_c = \sum_{m=1}^{M}\mathbf{1}(s^{\text{OOS}}_{c,m} < s^{\text{OOS}}_{c,m^*_c}) + \frac{1}{2}\left(\sum_{m=1}^{M}\mathbf{1}(s^{\text{OOS}}_{c,m} = s^{\text{OOS}}_{c,m^*_c}) - 1\right)$$
   $$\omega_c = \frac{\text{rank}_c + 1}{M + 1} \in (0, 1), \qquad \lambda_c = \ln\!\left(\frac{\omega_c}{1 - \omega_c}\right)$$
   $$\text{PBO} = \frac{1}{C}\sum_{c=1}^{C}\mathbf{1}(\lambda_c \le 0)$$

### 4.3 Pass & Graveyard Criteria
- **PASS:** $\text{PBO} \le 0.25$, $\overline{S_{\text{WF,OOS}}} \ge 0.30$, and positive OOS fold fraction $\ge 0.60$.
- **GRAVEYARD trigger:** $\text{PBO} \ge 0.50$ or $\overline{S_{\text{WF,OOS}}} \le 0.0$.

---

## 5. Gate 5 — Deflated Sharpe Ratio (DSR) & Multiple-Testing Haircut Gate (`deflated_sharpe`)

Enforces `docs/GROUND_TRUTH.md §5` (`REGISTRY_TRIALS`, `FIRM_SR_SD = 0.91`, `PORTFOLIO_GATES`).

### 5.1 Honest Cumulative Trial Accounting
$$N_{\text{eff}} = N_{\text{registry}} + N_{\text{prior\_ledger}} + N_{\text{candidate}}$$
where $N_{\text{registry}}$ defaults read-only to `apex.trials.REGISTRY_TRIALS` ($320$), $N_{\text{prior\_ledger}}$ sums all trials previously evaluated in the graveyard/certificate ledger (including every failed/graveyard candidate!), and $N_{\text{candidate}} \ge 1$ is the number of trials searched to construct the candidate.

### 5.2 Non-Normal Sharpe SE & Bailey–López de Prado (2014) Hurdle
On baseline net returns $r_0, \dots, r_{T-1}$ with per-period Sharpe $\widehat{SR}$, skewness $\gamma_3$, and excess kurtosis $\kappa_{\text{ex}} = \gamma_4 - 3$:
$$\sigma_{\widehat{SR}} = \sqrt{\frac{\max\!\left(1 - \gamma_3 \widehat{SR} + \frac{\kappa_{\text{ex}} + 2}{4}\widehat{SR}^2,\; 10^{-12}\right)}{T - 1}}$$
Let cross-trial annualized Sharpe dispersion be $\sigma_{\text{trials}} = \max(\text{FIRM\_SR\_SD},\; \hat{\sigma}_{\text{matrix}})$ (where $\hat{\sigma}_{\text{matrix}}$ is the empirical cross-sectional annualized Sharpe SD if a multi-trial matrix is supplied, floored at APEX's `FIRM_SR_SD = 0.91`), so $V[\widehat{SR}] = \sigma_{\text{trials}}^2 / P$. With Euler–Mascheroni constant $\gamma \approx 0.5772156649015329$:
$$SR^*_{\text{per}} = \begin{cases} 0, & N_{\text{eff}} \le 1 \\ \sqrt{V[\widehat{SR}]}\left[(1 - \gamma)\Phi^{-1}\!\left(1 - \frac{1}{N_{\text{eff}}}\right) + \gamma\Phi^{-1}\!\left(1 - \frac{1}{N_{\text{eff}} e}\right)\right], & N_{\text{eff}} > 1 \end{cases}$$
$$\text{PSR} = \Phi\!\left(\frac{\widehat{SR}}{\sigma_{\widehat{SR}}}\right), \qquad \text{DSR} = \Phi\!\left(\frac{\widehat{SR} - SR^*_{\text{per}}}{\sigma_{\widehat{SR}}}\right)$$

### 5.3 Pass & Graveyard Criteria
- **PASS:** $T \ge 120$, $\text{PSR} \ge 0.95$, and $\text{DSR} \ge 0.90$.
- **GRAVEYARD trigger:** $\text{DSR} < 0.50$ whenever $N_{\text{eff}} \ge 50$ (indistinguishable from multiple-testing noise).

---

## 6. Gate 6 — Regime Robustness Gate (`regime_robustness`)

### 6.1 Four-Regime Market Partition
Using underlying asset price $P_t$, bar return $R_t$, rolling $W$-bar return $m_t$, rolling $W$-bar volatility $\sigma_t$, rolling $W$-bar Kaufman efficiency ratio $\text{ER}_t$, and trailing 60-bar drawdown $\text{dd}_t$ (default $W = 20$):
1. **`CRASH_STRESS`:** $(\text{dd}_t \ge \max(0.06, Q_{0.85}(\text{dd})) \land m_t < 0)$ OR $(R_t \le Q_{0.05}(R) \land \sigma_t \ge Q_{0.75}(\sigma))$ OR $(m_t \le -1.5\,\sigma_t\sqrt{W})$.
2. **`CALM_BULL`:** Not `CRASH_STRESS`, with $m_t > 0$ and $\sigma_t \le Q_{0.50}(\sigma)$.
3. **`TREND_VOL`:** Not `CRASH_STRESS`, with $\sigma_t > Q_{0.50}(\sigma)$ and $(\text{ER}_t \ge Q_{0.50}(\text{ER}) \lor |m_t| \ge 0.75\,\sigma_t\sqrt{W})$.
4. **`CHOP_MEAN_REVERT`:** All remaining bars.

### 6.2 Concentration & Outlier-Week Limits
Let $P_{\text{tot}} = \sum_{t=0}^{T-1} r^{\text{net}}_t$. Partition bars into non-overlapping 7-day calendar week buckets $w \in \mathcal{W}$. For $P_{\text{tot}} > 0$:
$$\text{max\_regime\_pnl\_share} = \max_{g} \frac{\sum_{t \in g} r^{\text{net}}_t}{P_{\text{tot}}}, \qquad \text{max\_week\_pnl\_share} = \max_{w \in \mathcal{W}} \frac{\sum_{t \in w} r^{\text{net}}_t}{P_{\text{tot}}}$$
- **Standard Alpha (`is_tail_hedge=False`):** Fails if $P_{\text{tot}} \le 0$, OR `max_regime_pnl_share > 0.85`, OR `max_week_pnl_share > 0.85`, OR fewer than `min_positive_regimes = 2` populated regimes ($\ge 10$ bars) achieve positive net PnL.
- **Explicit Tail-Hedge Sleeve (`is_tail_hedge=True`):** Exempt from the 85% single-regime / single-week concentration caps **only if** $P_{\text{tot}} > 0$ and the sleeve generates strictly positive net PnL during `CRASH_STRESS` bars.

---

## 7. Gate 7 — Orthogonality & Marginal Portfolio Sharpe Contribution Gate (`orthogonality`)

Let $r_P$ be the existing portfolio return series (equal-weighted aggregate of supplied sleeve returns, or underlying asset buy-and-hold benchmark when no existing sleeves are provided) and $r_C$ be the candidate net return series.

1. **Pearson & Sleeve Correlation:** $\rho = \text{corr}(r_C, r_P)$, $\rho_{\max,\text{sleeve}} = \max_s |\text{corr}(r_C, r_s)|$.
2. **Downside Tail Correlation:** Over portfolio downside tail mask $\mathcal{D} = \{t : r_{P,t} \le Q_{0.15}(r_P)\}$ (with at least $\min(T, \max(10, \lfloor 0.15 T \rfloor))$ observations):
   $$\rho_{\text{tail}} = \text{corr}(r_{C,\mathcal{D}}, r_{P,\mathcal{D}})$$
3. **Marginal Portfolio Sharpe Contribution ($\Delta \text{SR}_P$):**
   Vol-match candidate to existing portfolio volatility $\tilde{r}_C = r_C \cdot \frac{\sigma_P}{\max(\sigma_C, 10^{-12})}$ (or raw $r_C$ if $\sigma_P = 0$), blend at $w = 0.10$:
   $$r_{\text{blend}} = (1 - w) r_P + w \tilde{r}_C, \qquad \Delta \text{SR}_P = \widehat{SR}_{\text{ann}}(r_{\text{blend}}) - \widehat{SR}_{\text{ann}}(r_P)$$
   Also report the Grinold–Kahn infinitesimal edge $\widehat{SR}_{\text{ann}}(r_C) - \rho\,\widehat{SR}_{\text{ann}}(r_P)$.

- **PASS:** $|\rho| \le 0.60$, $\rho_{\max,\text{sleeve}} \le 0.75$, $\rho_{\text{tail}} \le 0.70$, and $\Delta \text{SR}_P > 0.0$.

---

## 8. Gate 8 — Parameter Stability / Cliff-Sensitivity Gate (`parameter_stability`)

For every numeric (non-boolean `int`/`float`) parameter $\theta_k$ in `candidate.params`, evaluate coordinate perturbations $\theta_k(1 \pm \delta)$ ($\delta = 0.15$, enforcing at least $\pm 1$ for integer parameters within domain bounds) plus joint diagonal perturbations $\boldsymbol{\theta}(1 \pm \delta)$ when $\ge 2$ numeric parameters exist.

Compute baseline net Sharpe $S(\boldsymbol{\theta})$ and each neighbor's net Sharpe $S(\boldsymbol{\theta}^{(j)})$:
$$\text{stability\_ratio} = \begin{cases} \dfrac{\min_j S(\boldsymbol{\theta}^{(j)})}{S(\boldsymbol{\theta})}, & S(\boldsymbol{\theta}) > 0 \text{ and } M_{\text{nb}} \ge 1 \\ 1.0, & S(\boldsymbol{\theta}) > 0 \text{ and } M_{\text{nb}} = 0 \text{ (parameter-free)} \\ 0.0, & \text{otherwise} \end{cases}$$

- **PASS:** $S(\boldsymbol{\theta}) > 0$, $\min_j S(\boldsymbol{\theta}^{(j)}) > 0$, and `stability_ratio >= 0.60`.
- **GRAVEYARD trigger:** Parameterized candidate suffers a total cliff collapse ($\min_j S(\boldsymbol{\theta}^{(j)}) \le 0.0$).

---

## 9. Gate 9 — Cryptographic Graveyard & Promotion Certificate Ledger (`graveyard_ledger`)

### 9.1 Verdict Precedence State Machine
1. **`GRAVEYARD`:** Any hard disqualifier triggered (Gate 1 lookahead/non-determinism; Gate 2 severe latency collapse; Gate 3 non-positive 1x/2x Sharpe, breakeven $< 1.5\times$, PF $\le 1.0$, or MDD $\ge 50\%$; Gate 4 PBO $\ge 0.50$ or non-positive WF OOS Sharpe; Gate 5 DSR $< 0.50$ at $N_{\text{eff}} \ge 50$; Gate 6 non-positive total PnL; Gate 8 parameterized cliff collapse $\min_j S \le 0$).
2. **`ITERATE`:** Zero hard disqualifiers, but one or more soft promotion bars failed.
3. **`PROMOTE_TO_PAPER`:** Zero hard disqualifiers AND zero soft failures across all 9 gates.

### 9.2 Tamper-Evident SHA-256 Hash Chain
Every verdict (whether `PROMOTE_TO_PAPER`, `ITERATE`, or `GRAVEYARD`) is sealed into an append-only SHA-256 hash chain:
$$h_0^{\text{prev}} = \text{"0"}^{64}, \qquad h_i = \text{SHA256}\!\left(\text{CanonicalJSON}(\text{record}_i \setminus \{\text{"certificate\_hash"}\})\right), \qquad h_{i+1}^{\text{prev}} = h_i$$
where `CanonicalJSON` uses `sort_keys=True, separators=(",", ":"), allow_nan=False` and contains **no wall-clock timestamps**, guaranteeing bit-for-bit deterministic certificate hashes for identical inputs. Persisting to JSONL (`ledger_path`) prevents silent trial-count amnesia across sessions; `verify_graveyard_ledger` detects any post-hoc deletion, insertion, or field modification.
