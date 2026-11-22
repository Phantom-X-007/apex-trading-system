# APEX Paper-vs-Live Execution Drift Forensics & Online CUSUM Alpha-Decay Circuit-Breaker — Mathematical Specification

- **Status:** Pending spec (Creative Idea #8 — offline advisory-only execution forensics & sequential change-point module; zero live order, signing, or network path)
- **Target module:** `apex/execution/shadow_drift_forensics.py`
- **Test suite:** `tests/test_shadow_drift_forensics.py`
- **Dependencies:** Python stdlib (`dataclasses`, `decimal`, `math`, `typing`) + `numpy` only. Zero network calls, zero disk I/O, zero signing/live imports, strictly deterministic, `advisory_only=True`, and strictly RFC 8259 JSON-safe (`allow_nan=False`).

---

## 0. Domain Boundaries, Conventions & Ground Truth Alignment

This specification obeys `docs/GROUND_TRUTH.md` (§0, §1, §2, §3, §4, §6):

- **Advisory-only offline analytics (`advisory_only=True`):** Every function is a pure transformation from explicit in-memory trade comparison records or scalar drift series to immutable dataclasses or JSON-safe Python dicts. Nothing reads disk, hits the network, signs transactions, or mutates live risk state. All outputs carry `advisory_only=True` and reject `advisory_only=False`.
- **Exact decimal accounting (`GROUND_TRUTH.md` §0.2):** All 7 PnL drift buckets, expected/live PnL totals, and portfolio/sleeve/venue aggregates are computed internally using `decimal.Decimal` (28-digit precision) before coercion to JSON-safe floats, guaranteeing exact zero-residual accounting across arbitrary notionals.
- **Clock domains & causality (`GROUND_TRUTH.md` §0.2, §2, §6.1):**
  - Timestamps are integer epoch milliseconds in naive UTC (`decision_ts_ms`, `arrival_ts_ms`).
  - Causal ordering enforces `arrival_ts_ms >= decision_ts_ms` on every record, and records are ordered deterministically by `(arrival_ts_ms, decision_ts_ms, trade_id)` before running sequential change-point detection.
  - Every step $t$ of `run_cusum_drift_detector_causal` uses strictly $x_0, \dots, x_t$ with zero lookahead into $t' > t$.
- **Side sign convention:**
  $$s = \begin{cases} +1 & \text{if side} \in \{\text{"buy"}, \text{"long"}\} \\ -1 & \text{if side} \in \{\text{"sell"}, \text{"short"}\} \end{cases}$$
- **PnL drift sign convention:**
  $$\Delta\text{PnL} = \text{PnL}_{\text{live}} - \text{PnL}_{\text{expected}}$$
  - $\Delta\text{PnL} < 0$: **adverse drift / drag** (live underperformed paper).
  - $\Delta\text{PnL} > 0$: **favorable drift / tailwind** (live outperformed paper).
- **Fee & rebate sign convention (`GROUND_TRUTH.md` §1.1, `tca_and_algos.py`):**
  - `fee_bp > 0` / `fee_usd > 0`: fee **paid** to venue (reduces PnL). Default `modeled_fee_bp = 4.5` bp (Hyperliquid perp base taker tier).
  - `fee_bp < 0` / `fee_usd < 0`: maker **rebate received** from venue (increases PnL).
- **Funding accrual sign convention (`GROUND_TRUTH.md` §1.1):**
  - `modeled_funding_usd` / `actual_funding_usd` are signed USD cashflows: **positive = funding received**, **negative = funding paid**. (On Hyperliquid hourly perps, a long pays a positive rate $\implies$ negative cashflow; a short receives a positive rate $\implies$ positive cashflow.)

---

## 1. 7-Bucket Zero-Residual Paper-vs-Live PnL Drift Decomposition

### 1.1 Trade State Variables

For a paired paper-vs-live trade record:

| Variable | Symbol | Units / Constraints | Meaning |
|---|---|---|---|
| Side sign | $s$ | $\{-1, +1\}$ | $+1$ buy/long, $-1$ sell/short |
| Paper target qty | $Q_{\text{paper}}$ | base units ($\ge 0$) | Ideal model target quantity before venue constraints |
| Submitted qty | $Q_{\text{sub}}$ | base units ($\ge 0$) | Live submitted quantity after lot-size, $10 min-notional, and risk/position cap rounding (defaults to $Q_{\text{paper}}$) |
| Live filled qty | $Q_{\text{fill}}$ | base units ($\ge 0$) | Actual filled quantity on live venue |
| Unfilled qty | $Q_{\text{unfilled}}$ | base units | $Q_{\text{sub}} - Q_{\text{fill}}$ (positive on partial fills / maker queue misses / IOC cancels) |
| Decision price | $P_d$ | USD / unit ($> 0$) | Benchmark mid price at signal decision timestamp $t_d$ |
| Arrival price | $P_a$ | USD / unit ($> 0$) | Benchmark mid price at live order arrival timestamp $t_a \ge t_d$ |
| Markout / exit price | $P_m$ | USD / unit ($> 0$) | Shared valuation / exit price at end of evaluation horizon |
| Modeled exec price | $P_p$ | USD / unit ($> 0$) | $P_d \big(1 + s \cdot \text{slip}^{\text{mod}}_{\text{bp}} / 10^4\big)$ (or explicit `paper_exec_price`) |
| Arrival-shifted paper price | $P_p^{(a)}$ | USD / unit ($> 0$) | $P_a + (P_p - P_d)$ (modeled slippage applied relative to arrival mid $P_a$) |
| Live fill VWAP | $P_\ell$ | USD / unit ($> 0$ if $Q_{\text{fill}} > 0$) | Actual realized VWAP execution price on live fills |
| Modeled fee per unit | $\phi_p$ | USD / unit | $P_p \cdot f_{\text{mod}} / 10^4$ |
| Paper modeled fee | $\text{Fee}_{\text{paper}}$ | USD | $Q_{\text{paper}} \cdot \phi_p$ |
| Actual live fee | $\text{Fee}_{\text{live}}$ | USD | Explicit `live_fee_usd`, else $Q_{\text{fill}} \cdot P_\ell \cdot f_{\text{live}} / 10^4$ ($0$ when $Q_{\text{fill}} = 0$) |
| Modeled / live funding | $C^{\text{fund}}_{\text{mod}}, C^{\text{fund}}_{\text{live}}$ | USD (signed) | Expected vs realized funding cashflows ($+$ received, $-$ paid) |

Benchmark notional for basis-point scaling:
$$N_{\text{ref}} = \begin{cases} Q_{\text{paper}} \cdot P_d & \text{if } Q_{\text{paper}} > 0 \\ \max(Q_{\text{sub}} P_d,\; Q_{\text{fill}} P_\ell) & \text{if } Q_{\text{paper}} = 0 \end{cases}$$
Every USD quantity $X_{\$}$ converts to basis points via $X_{\text{bp}} = (X_{\$} / N_{\text{ref}}) \cdot 10^4$ (defined as $0.0$ if $N_{\text{ref}} = 0$).

### 1.2 Expected (Paper) PnL and Calculated Live PnL

$$\text{PnL}_{\text{expected}}^{\text{calc}} = s \cdot Q_{\text{paper}} (P_m - P_p) - Q_{\text{paper}} \phi_p + C^{\text{fund}}_{\text{mod}}$$

$$\text{PnL}_{\text{live}}^{\text{calc}} = s \cdot Q_{\text{fill}} (P_m - P_\ell) - \text{Fee}_{\text{live}} + C^{\text{fund}}_{\text{live}}$$

When external ledger figures `reported_expected_pnl_usd` or `reported_live_pnl_usd` are absent, $\text{PnL}_{\text{expected}} = \text{PnL}_{\text{expected}}^{\text{calc}}$ and $\text{PnL}_{\text{live}} = \text{PnL}_{\text{live}}^{\text{calc}}$. When supplied from an exchange/ledger reconciliation feed, total drift is evaluated against the reported PnLs so any discrepancy surfaces explicitly in Bucket 7 (`unexplained_residual_usd`).

### 1.3 Exact Telescoping Chain & 7-Bucket Formulas

Define the chronological sequence of intermediate PnL states from Paper ($V_0$) to Calculated Live ($V_6$):

$$\begin{aligned}
V_0 &= s\,Q_{\text{paper}}(P_m - P_p) - Q_{\text{paper}}\phi_p + C^{\text{fund}}_{\text{mod}} && (\text{Paper model}) \\
V_1 &= s\,Q_{\text{sub}}(P_m - P_p) - Q_{\text{sub}}\phi_p + C^{\text{fund}}_{\text{mod}} && (\text{After venue sizing/rounding}) \\
V_2 &= s\,Q_{\text{sub}}(P_m - P_p^{(a)}) - Q_{\text{sub}}\phi_p + C^{\text{fund}}_{\text{mod}} && (\text{After decision}\to\text{arrival delay}) \\
V_3 &= s\,Q_{\text{fill}}(P_m - P_p^{(a)}) - Q_{\text{fill}}\phi_p + C^{\text{fund}}_{\text{mod}} && (\text{After partial fills / queue misses}) \\
V_4 &= s\,Q_{\text{fill}}(P_m - P_\ell) - Q_{\text{fill}}\phi_p + C^{\text{fund}}_{\text{mod}} && (\text{After realized spread \& impact}) \\
V_5 &= s\,Q_{\text{fill}}(P_m - P_\ell) - \text{Fee}_{\text{live}} + C^{\text{fund}}_{\text{mod}} && (\text{After actual fee tier}) \\
V_6 &= s\,Q_{\text{fill}}(P_m - P_\ell) - \text{Fee}_{\text{live}} + C^{\text{fund}}_{\text{live}} && (\text{After actual funding accrual})
\end{aligned}$$

The 7 exact PnL drift buckets (each in USD; negative = drag, positive = tailwind) are:

1. **Signal Timing Drift** ($V_2 - V_1$ — arrival price move between $t_d$ and $t_a$):
   $$B_1 = \text{signal\_timing\_drift\_usd} = -s \cdot Q_{\text{sub}} \cdot (P_a - P_d)$$
2. **Spread & Impact Drift** ($V_4 - V_3$ — realized fill price vs arrival price beyond modeled slippage):
   $$B_2 = \text{spread\_and\_impact\_drift\_usd} = -s \cdot Q_{\text{fill}} \cdot \big(P_\ell - P_p^{(a)}\big) = -Q_{\text{fill}} \Big[ s(P_\ell - P_a) - s(P_p - P_d) \Big]$$
   *(Zero when $Q_{\text{fill}} = 0$.)*
3. **Fill-Rate Opportunity Drift** ($V_3 - V_2$ — unfilled/partial-fill quantity valued at markout minus avoided fee):
   $$B_3 = \text{fill\_rate\_opportunity\_drift\_usd} = -Q_{\text{unfilled}} \cdot \Big[ s\big(P_m - P_p^{(a)}\big) - \phi_p \Big]$$
   where $Q_{\text{unfilled}} = Q_{\text{sub}} - Q_{\text{fill}}$. Missing a profitable trade ($s(P_m - P_p^{(a)}) > \phi_p$) yields negative drag partially cushioned by the avoided modeled fee $+Q_{\text{unfilled}}\phi_p$; avoiding a flat/losing trade yields positive drift.
4. **Fee Tier Drift** ($V_5 - V_4$ — modeled fee on filled quantity minus actual live fee paid):
   $$B_4 = \text{fee\_tier\_drift\_usd} = Q_{\text{fill}} \phi_p - \text{Fee}_{\text{live}} = -\big(\text{Fee}_{\text{live}} - Q_{\text{fill}}\phi_p\big)$$
   Negative when live pays a worse fee tier (e.g., taker fallback at 4.5 bp vs modeled 1.5 bp maker); positive when live captures a maker rebate or volume tier discount.
5. **Funding Accrual Drift** ($V_6 - V_5$ — actual realized funding minus modeled funding):
   $$B_5 = \text{funding\_accrual\_drift\_usd} = C^{\text{fund}}_{\text{live}} - C^{\text{fund}}_{\text{mod}}$$
6. **Sizing & Rounding Drift** ($V_1 - V_0$ — lot-size, $10 min-notional, or position/margin cap rounding delta):
   $$B_6 = \text{sizing\_and\_rounding\_drift\_usd} = (Q_{\text{sub}} - Q_{\text{paper}}) \cdot \big[ s(P_m - P_p) - \phi_p \big]$$
7. **Unexplained Residual** (Accounting Reconciliation Break Detector):
   $$B_7 = \text{unexplained\_residual\_usd} = (\text{PnL}_{\text{live}} - \text{PnL}_{\text{expected}}) - \sum_{k=1}^{6} B_k$$

### 1.4 Proof of Exact Zero-Residual Identity

Because $B_1 + B_2 + B_3 + B_4 + B_5 + B_6 = (V_2 - V_1) + (V_4 - V_3) + (V_3 - V_2) + (V_5 - V_4) + (V_6 - V_5) + (V_1 - V_0)$, every intermediate state $V_1, V_2, V_3, V_4, V_5$ cancels identically:

$$\sum_{k=1}^{6} B_k \equiv V_6 - V_0 \equiv \text{PnL}_{\text{live}}^{\text{calc}} - \text{PnL}_{\text{expected}}^{\text{calc}}$$

Checking term-by-term:
- **Price terms:**
  - Coeff of $s Q_{\text{fill}}$: $-(P_\ell - P_a - P_p + P_d) + (P_m - P_a - P_p + P_d) = P_m - P_\ell$.
  - Coeff of $s Q_{\text{sub}}$: $-(P_a - P_d) - (P_m - P_a - P_p + P_d) + (P_m - P_p) = 0$.
  - Coeff of $s Q_{\text{paper}}$: $-(P_m - P_p)$.
- **Fee terms:** $(Q_{\text{sub}} - Q_{\text{fill}})\phi_p + Q_{\text{fill}}\phi_p - \text{Fee}_{\text{live}} - (Q_{\text{sub}} - Q_{\text{paper}})\phi_p = Q_{\text{paper}}\phi_p - \text{Fee}_{\text{live}}$.
- **Funding terms:** $C^{\text{fund}}_{\text{live}} - C^{\text{fund}}_{\text{mod}}$.

**Reconciliation invariant:**
- On every reconciled trade, $|B_7| < 10^{-8}\text{ USD}$ (exact `0.0` in Decimal, and $|\sum_{k=1}^6 B_k - (\text{PnL}_{\text{live}} - \text{PnL}_{\text{expected}})| < 10^{-9}$ in IEEE 754 float64).
- Any trade with $|B_7| \ge 10^{-8}\text{ USD}$ sets `accounting_break = True`, flagging a missing fill, unlogged transfer, ADL/liquidation event, foreign fill, or ledger mark break.
- By linearity of summation, the exact 7-bucket identity holds identically for every portfolio, per-sleeve, per-venue, and per-(sleeve, venue) aggregate in both USD and notional-weighted basis points.

---

## 2. Online CUSUM & Two-Sided Page-Hinkley Alpha-Decay Circuit-Breaker

### 2.1 Strictly Causal Sequential Recursions

Given a chronologically ordered series of per-trade drift observations $x_0, x_1, \dots, x_{T-1}$ in basis points (where $x_t < \mu_0$ indicates adverse drift / live underperformance), with target in-control mean $\mu_0 = \text{target\_mean\_bp}$ (default `0.0`), allowance $k = \text{allowance\_k\_bp} > 0$ (default `1.5`), warning threshold $h_{\text{warn}} = \text{warn\_h\_bp} > 0$ (default `12.0`), and halt threshold $h_{\text{halt}} = \text{halt\_h\_bp} > h_{\text{warn}}$ (default `25.0`):

Initialize $S_{-1}^{-} = S_{-1}^{+} = \text{PH}_{-1}^{-} = \text{PH}_{-1}^{+} = 0$, $\bar{x}_{-1} = 0$, $M_{2,-1} = 0$. For each step $t = 0, 1, \dots, T-1$:

1. **One-Sided Downward CUSUM (primary risk circuit-breaker, Page 1954):**
   $$S_t^{-} = \max\!\left(0,\; S_{t-1}^{-} + (\mu_0 - x_t - k)\right)$$
2. **One-Sided Upward CUSUM (model-miscalibration diagnostic):**
   $$S_t^{+} = \max\!\left(0,\; S_{t-1}^{+} + (x_t - \mu_0 - k)\right)$$
3. **Strictly Causal Running Mean & Standard Deviation (Welford 1962):**
   $$\bar{x}_t = \bar{x}_{t-1} + \frac{x_t - \bar{x}_{t-1}}{t + 1}, \qquad M_{2,t} = M_{2,t-1} + (x_t - \bar{x}_{t-1})(x_t - \bar{x}_t), \qquad s_t = \begin{cases} 0 & t = 0 \\ \sqrt{M_{2,t} / t} & t \ge 1 \end{cases}$$
4. **Two-Sided Page-Hinkley Change-Point Detector (running-mean self-centering):**
   $$\text{PH}_t^{-} = \max\!\left(0,\; \text{PH}_{t-1}^{-} + (\bar{x}_t - x_t - k)\right)$$
   $$\text{PH}_t^{+} = \max\!\left(0,\; \text{PH}_{t-1}^{+} + (x_t - \bar{x}_t - k)\right)$$
   *(By Page's theorem, $\max(0, U_{t-1} + g_t) \equiv \sum_{j=0}^t g_j - \min(0, \min_{0 \le j \le t} \sum_{r=0}^j g_r)$ identically, while the recursive reflected form avoids catastrophic floating-point cancellation on long streams.)*

**Causal invariance guarantee (`GROUND_TRUTH.md` §6.5):** Every quantity at index $t$ is a pure function of $(x_0, \dots, x_t)$. Modifying, permuting, or truncating $x_{t+1}, \dots, x_{T-1}$ leaves `steps[0..t]` **bit-for-bit identical**.

### 2.2 Circuit-Breaker State Machine & Throttle Multipliers

Driven strictly by downward adverse drift $S_t^{-}$ (favorable live outperformance $S_t^{+}$ never halts a profitable sleeve, obeying `GROUND_TRUTH.md` §0.1/§4):

| State | Condition (at step $t$) | Recommended Throttle Multiplier | Latch Behavior |
|---|---|---|---|
| `GREEN` | Not halted and $S_t^{-} < h_{\text{warn}}$ | `1.0` | Normal paper/live shadow health |
| `YELLOW_THROTTLE_50PCT` | Not halted and $h_{\text{warn}} \le S_t^{-} < h_{\text{halt}}$ | `0.5` | Advisory 50% size throttle; recovers to `GREEN` if $S_t^{-}$ decays below $h_{\text{warn}}$ |
| `RED_HALT_SLEEVE` | $S_t^{-} \ge h_{\text{halt}}$ (or prior halt if `sticky_halt=True`) | `0.0` | Sticky by default (`sticky_halt=True`) until human review & reset (`GROUND_TRUTH.md` §4) |

### 2.3 Calibrated ARL0 (Null Average Run Length) & ARL1 (Detection Delay)

Suppose per-trade drift innovations follow $x_t \stackrel{\text{i.i.d.}}{\sim} \mathcal{N}(\mu_0 - \delta, \sigma^2)$, where $\delta = 0$ is the in-control null and $\delta > 0$ is an adverse downward shift (e.g., $\delta = 4.0\text{ bp/trade}$ adverse-selection leak). Define standardized parameters:
$$K = \frac{k}{\sigma}, \qquad H = \frac{h}{\sigma}, \qquad \Delta = \frac{\delta}{\sigma}, \qquad \theta = \Delta - K = \frac{\delta - k}{\sigma}$$

1. **Siegmund (1985) Analytical Overshoot Approximation** ($\rho_0 = 1.166$, $H_{\text{eff}} = H + \rho_0$):
   $$\text{ARL}(\delta) \approx \begin{cases} \dfrac{\exp(-2\theta H_{\text{eff}}) + 2\theta H_{\text{eff}} - 1}{2\theta^2} & \theta \neq 0 \\[10pt] H_{\text{eff}}^2 & \theta = 0 \end{cases}$$
   At $\delta = 0$ ($\theta = -K$):
   $$\text{ARL}_0 \approx \frac{\exp(2 K H_{\text{eff}}) - 2 K H_{\text{eff}} - 1}{2 K^2}$$
2. **Brook & Evans (1972) Exact Discrete-Time Markov Chain:** Partition $(0, h]$ into $m - 1$ cells of width $w = h / (m - 1)$ with midpoints $c_j = (j - \frac{1}{2})w$ ($j = 1, \dots, m - 1$) plus reflected point mass $c_0 = 0$. Transition sub-matrix $R \in \mathbb{R}^{m \times m}$ under increment $Y \sim \mathcal{N}(\delta - k, \sigma^2)$ uses exact Gaussian CDF $\Phi(z) = \frac{1}{2}(1 + \operatorname{erf}(z/\sqrt{2}))$; solving $(I - R)\mathbf{L} = \mathbf{1}$ yields exact $\text{ARL} = L_0$.
3. **JSON-safe finite cap:** Extremely large ARLs ($> 10^{12}$ trades) are capped at `1e12` so outputs never emit `inf`.

#### Default Parameter Calibration Table (`k = 1.5 bp`, `warn_h = 12.0 bp`, `halt_h = 25.0 bp`, Brook & Evans 64-state Markov chain)

| Per-trade drift noise $\sigma$ (bp) | Null $\text{ARL}_0$ (`YELLOW`, 12 bp) | Null $\text{ARL}_0$ (`RED`, 25 bp) | `-4 bp` leak $\text{ARL}_1$ (`YELLOW`) | `-4 bp` leak $\text{ARL}_1$ (`RED`) |
|---|---|---|---|---|
| `2.0 bp` | `40,179` trades | `6.56 × 10^8` trades | `5.51` trades | `10.71` trades |
| `2.5 bp` | `1,748` trades | `8.84 × 10^5` trades | `5.55` trades | `10.75` trades |
| `3.0 bp` | `335` trades | `26,204` trades | `5.55` trades | `10.75` trades |
| `4.0 bp` | `65.9` trades | `896` trades | `5.44` trades | `10.64` trades |

*(Optimal allowance $k = \delta^* / 2 = 1.5\text{ bp}$ targets adverse leaks $\delta^* \ge 3.0\text{ bp/trade}$ while keeping false-halt rates negligible under realistic execution noise.)*

---

## 3. Root-Cause Attribution, Venue Ranking & APEX Terminal Diagnostics

### 3.1 Gross-Drag Share Attribution

Across all `(venue, bucket)` cells $(v, k)$ with aggregate drift $B_{v,k}$ (USD), define total gross negative drag:
$$D_{\text{gross}} = \sum_{v} \sum_{k=1}^{7} \max(0,\; -B_{v,k})$$
For each adverse cell with $B_{v,k} < 0$, its attributed drag share is:
$$\text{share}_{v,k} = \frac{-B_{v,k}}{D_{\text{gross}}} \times 100\% \in (0\%, 100\%]$$
This guarantees shares are bounded in $[0\%, 100\%]$, sum to $100\%$ across all negative-drag cells, and collapse identically to $-B_{v,k} / |\text{total\_drift\_usd}| \times 100\%$ whenever all non-zero buckets are adverse.

### 3.2 Plain-English Cause Mapping

Each `(venue, bucket)` maps deterministically to a plain-English operational diagnosis:
- `fill_rate_opportunity_drift_usd`: `"Maker queue misses on <venue>"` when maker-intent unfilled quantity accounts for $\ge 50\%$ of that venue's unfilled quantity (or `reject_reason` cites queue/maker), otherwise `"Partial fills / missed liquidity on <venue>"`.
- `signal_timing_drift_usd`: `"Decision-to-arrival timing lag on <venue>"`.
- `spread_and_impact_drift_usd`: `"Excess spread and market impact slippage on <venue>"`.
- `fee_tier_drift_usd`: `"Higher-than-modeled fee tier / taker fallback fees on <venue>"`.
- `funding_accrual_drift_usd`: `"Adverse funding accrual divergence on <venue>"`.
- `sizing_and_rounding_drift_usd`: `"Lot-size / min-notional / cap rounding drag on <venue>"`.
- `unexplained_residual_usd`: `"ACCOUNTING BREAK (unexplained reconciliation residual) on <venue>"`.

---

## 4. Verification & Acceptance Criteria

Implemented offline in `tests/test_shadow_drift_forensics.py`:
1. **Zero-residual algebraic identity:** Across 250+ randomized long/short trades spanning partial fills, zero fills, fee mismatches, maker rebates, timing lag, funding divergence, and lot/cap rounding, $|\sum_{k=1}^6 B_k - (\text{PnL}_{\text{live}} - \text{PnL}_{\text{expected}})| < 10^{-9}$ and $|B_7| < 10^{-8}$ per trade and across portfolio/sleeve/venue aggregates.
2. **Accounting break detection:** Mismatched `reported_live_pnl_usd` sets `accounting_break = True` with exact signed `unexplained_residual_usd` and emits a critical advisory alert.
3. **CUSUM null stability & leak sensitivity:** Zero-mean noise stays `GREEN` with low false-positive rate; injected `-4 bp/trade` leak rapidly escalates `GREEN` $\to$ `YELLOW_THROTTLE_50PCT` (`0.5`) $\to$ `RED_HALT_SLEEVE` (`0.0`); favorable drift never halts.
4. **Bit-for-bit causal lookahead invariance (`GROUND_TRUTH.md` §6.5):** Truncating or violently scrambling future observations after any cutoff $c$ leaves `steps[0..c]` bit-for-bit identical.
5. **Executive attribution & venue ranking:** Maker queue miss scenario attributes exact drag percentage to `"Maker queue misses on hyperliquid"` and ranks degraded venues/sleeves deterministically.
6. **JSON safety & AST purity audit:** `json.dumps(..., allow_nan=False)` round-trips all outputs; AST inspection proves pure stdlib + numpy with zero network, disk I/O, signing, or live-OMS imports/calls.
