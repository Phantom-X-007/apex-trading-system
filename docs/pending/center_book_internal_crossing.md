# Architecture & Mathematical Specification: Wave 31-B "Center Book" Internal Crossing, Alpha-Decay Half-Life Scheduler & Netting Fragility Shield

**Status:** DRAFT pre-registration & architecture specification (Wave 31-B, **Pure Lane A**). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial registry (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until owner review. Strictly offline / paper-shadow (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `live_order_capable = False`, zero `apex.live.*` imports, zero live order capability).

- **Implementation module:** [`apex/center_book_netter_engine.py`](../../apex/center_book_netter_engine.py) (`SCHEMA = "apex.center_book_netter.v1"`, Control Center target `v21.12.0`)
- **Verification suite:** [`tests/test_center_book_netter_engine.py`](../../tests/test_center_book_netter_engine.py)
- **Protected boundaries:** Zero edits to Lane B files, `docs/HL_EDGE.md`, `apex/trials.py`, or any active runner/key/state path. Strictly Three-Plane Isolated (APEX internal multi-pod netting never reads customer orders or holds customer funds).

---

## 0. Mission & Ground-Truth Invariants

In a multi-pod institutional platform (Citadel / Millennium "Center Book" architecture) operating 22 paper books, 10 desks, 83 strategies, and 11 bots simultaneously, two structural drags destroy firm-wide Sharpe if pods trade independently:

1. **Internal Crossing Friction Tax:** Pod A buys BTC via taker IOC while Pod B sells BTC on the same venue in the same cycle — paying venue taker fees, crossing the full bid-ask spread twice, and suffering temporary market impact on offsetting orders that never needed to touch an external order book.
2. **Alpha-Decay Mismatch & Hidden-Factor Netting Fragility:** Fast microstructure signals (`O2`, `H14`, half-life in seconds) lose alpha when passively delayed, while slow multi-day signals (`roc_reset`, `trend_vt`, half-life in days–weeks) burn spread unnecessarily instead of waiting for natural internal crosses. Meanwhile, supposedly independent pods can silently converge onto a single hidden risk factor, collapsing cross-pod effective rank and leaving the firm exposed to synchronized deleveraging.

### Non-Negotiable Safety & Exactness Invariants (`docs/GROUND_TRUTH.md` §0)

1. **Exact `decimal.Decimal` Arithmetic:** All notional, quantity, price, spread, fee, market-impact, savings, attribution, eigendecomposition, and minimal-L2 hedge overlay calculations run in a private 80-digit `decimal.Context` (`localcontext`). Global Decimal context is never mutated.
2. **Zero-Drift Quantity & Notional Conservation:** For every `(venue, asset)` and every pod $k$:
   $$q_k \equiv q_{k,\text{internal}} + q_{k,\text{external}}, \qquad \sum_k |q_k| \equiv Q_{\text{crossed,gross}} + |Q_{\text{net}}|, \qquad \sum_k q_{k,\text{internal}} \equiv 0$$
   with **exact** `Decimal("0")` conservation residual (zero rounding drift even under repeating fractions such as $1/3$).
3. **Unconditional Risk-Reduction Bypass:** Any order flagged `reduce_only=True` or carrying `urgency_override` $\in \{\text{HALT}, \text{FLATTEN}, \text{STOP\_EXIT}, \text{RISK\_REDUCTION}\}$:
   - Receives **Tier-0 internal crossing priority** (filled first against opposing flow at zero fee and zero slippage);
   - Is **split into a dedicated `RR` residual ticket** so slow alpha pods can never delay it;
   - **NEVER** routes to `DEFER_TO_CROSS_WINDOW` — ALWAYS routes to `IMMEDIATE_IOC` with `priority_rank = 0` and `bypassed_deferral = True`.
4. **Fail-Closed Input Validation & Viewer-Safe Redaction:** Raw `bool`, `None`, `NaN`, `sNaN`, `Inf`, `-Inf`, non-positive mid prices, negative fees/spreads/notional limits, non-positive half-lives, future timestamps (`ts_ms > now_ms`), stale observations (`now_ms - ts_ms > max_age_ms`), mid-price oracle divergences exceeding `max_mid_divergence_bps` (default `50 bp`), forbidden secret/PII keys, and embedded secret literals (`0x` 64-hex keys, `sk-`, `ghp_`, `Bearer`, PEM blocks) fail closed immediately. Any 40-hex `0x` address is masked (`0x1234...abcd`). Output snapshots are strictly RFC-8259 JSON (`allow_nan=False`) and authenticated by canonical `snapshot_sha256` verified via constant-time `hmac.compare_digest`.

---

## 1. Subsystem 1 — Internal Crossing & Multi-Pod Netting (`CenterBookCrossEngine`)

### 1.1 Per-Asset Flow Decomposition

For each `(venue, asset)` at verifiable reference mid price $P > 0$, partition non-zero pod order desires $\{q_k\}$ into buy desires $\mathcal{B} = \{k : q_k > 0\}$ and sell desires $\mathcal{S} = \{k : q_k < 0\}$:

- Total buy desired quantity: $Q_{\text{buy}} = \sum_{i \in \mathcal{B}} q_i$
- Total sell desired quantity: $Q_{\text{sell}} = \sum_{j \in \mathcal{S}} |q_j|$
- Gross desired quantity: $Q_{\text{gross}} = Q_{\text{buy}} + Q_{\text{sell}}$
- One-sided internally matched quantity: $Q_{\text{match}} = \min(Q_{\text{buy}}, Q_{\text{sell}})$
- Two-sided internally crossed gross volume: $Q_{\text{crossed,gross}} = 2 Q_{\text{match}}$
- Signed net external residual: $Q_{\text{net}} = Q_{\text{buy}} - Q_{\text{sell}}$ (magnitude $|Q_{\text{net}}| = Q_{\text{gross}} - 2 Q_{\text{match}}$)
- Crossing efficiency ratio:
  $$\eta_{\text{cross}} = \frac{2 Q_{\text{match}}}{Q_{\text{gross}}} = \frac{N_{\text{crossed,gross}}}{N_{\text{gross}}} \in [0, 1].$$

### 1.2 Exact Tiered Hamilton / Largest-Remainder Allocation

Let $u = 10^{\min(e_{\text{default}}, \min_k e(q_k))}$ be the finest power-of-10 tick unit dividing every quantity in the asset group cleanly.

- On the **shorter side** ($Q_{\text{side}} = Q_{\text{match}}$), every pod receives 100% internal fill: $q_{k,\text{internal}} = q_k$, $q_{k,\text{external}} = 0$.
- On the **longer side** ($Q_{\text{side}} > Q_{\text{match}}$), pods are filled across two strict priority tiers:
  - **Tier 0:** Risk-reducing desires (`reduce_only=True`, `HALT`, `FLATTEN`, `STOP_EXIT`, `RISK_REDUCTION`, or position-shrinking deltas).
  - **Tier 1:** Normal alpha desires.
- Within a partially filled tier of integer capacities $n_k = |q_k|/u$ summing to $N_{\text{tier}}$ with remaining target integer units $M_{\text{rem}} < N_{\text{tier}}$:
  $$f_k = \left\lfloor \frac{M_{\text{rem}} \cdot n_k}{N_{\text{tier}}} \right\rfloor, \qquad r_k = (M_{\text{rem}} \cdot n_k) \bmod N_{\text{tier}}, \qquad L = M_{\text{rem}} - \sum_k f_k.$$
  Assign $+1$ tick unit to the top $L$ pods ordered deterministically by `(-r_k, pod_id, seq_idx)`. Because $M_{\text{rem}} < N_{\text{tier}} \implies f_k < n_k$, this satisfies $0 \le m_k \le n_k$ and $\sum_k m_k \equiv M_{\text{rem}}$ with **exact zero drift**.

### 1.3 Fair Pairwise Internal Crossing Attribution Ledger

Given exact buyer internal fills summing to $Q_{\text{match}}$ and exact seller internal fills summing to $Q_{\text{match}}$, a deterministic two-pointer sweep pairs `(buyer_pod, seller_pod)` at verifiable `reference_mid_price` $P$ with `0` internal fee (`buyer_fee_usd = seller_fee_usd = 0` under default `internal_cross_fee_bps = 0`). Both queues terminate at exact zero simultaneously, so:

- Every pod's standalone Sharpe and attribution remain unbiased at fair mid $P$;
- Firm-wide net PnL captures 100% of the saved external execution friction.

### 1.4 Convex Internal Crossing Cost Savings (USD & bps)

Using realistic no-mid-fill venue costs (`GROUND_TRUTH.md` §1.1: Hyperliquid base taker $f_{\text{taker}} = 4.5\text{ bp}$, maker $f_{\text{maker}} = 1.5\text{ bp}$, asset half-spread $s_{\text{half}}$) and standard square-root temporary market impact:

$$I_{\text{bps}}(N) = 10{,}000 \cdot Y \cdot \sigma_{\text{daily}} \cdot \sqrt{\frac{N}{\text{ADV}_{\text{usd}}}}, \qquad I_{\text{usd}}(N) = N \cdot \frac{I_{\text{bps}}(N)}{10{,}000} = \frac{Y \sigma_{\text{daily}}}{\sqrt{\text{ADV}_{\text{usd}}}} N^{3/2}.$$

Let $N_{\text{buy}} = Q_{\text{buy}} P$, $N_{\text{sell}} = Q_{\text{sell}} P$, $N_{\text{crossed,gross}} = 2 Q_{\text{match}} P$, and $N_{\text{ext}} = |Q_{\text{net}}| P$. By strict convexity of $x \mapsto x^{3/2}$ on $[0, \infty)$:

- **Fee saved:** $\text{Savings}_{\text{fee}} = N_{\text{crossed,gross}} \cdot \frac{\max(0, f_{\text{taker}} - f_{\text{int}})}{10{,}000}$
- **Spread saved:** $\text{Savings}_{\text{spread}} = N_{\text{crossed,gross}} \cdot \frac{s_{\text{half}}}{10{,}000}$
- **Market impact saved:** $\text{Savings}_{\text{impact}} = I_{\text{usd}}(N_{\text{buy}}) + I_{\text{usd}}(N_{\text{sell}}) - I_{\text{usd}}(N_{\text{ext}}) \ge 0$ (equals $0$ iff no crossing occurs; strictly positive whenever $Q_{\text{match}} > 0$)
- **Total savings:** $\text{Savings}_{\text{total}} = \text{Savings}_{\text{fee}} + \text{Savings}_{\text{spread}} + \text{Savings}_{\text{impact}}$
- **Basis-point yields:**
  $$\text{Savings}_{\text{bps,gross}} = \frac{\text{Savings}_{\text{total}}}{N_{\text{gross}}} \times 10{,}000, \qquad \text{Savings}_{\text{bps,crossed}} = \frac{\text{Savings}_{\text{total}}}{N_{\text{crossed,gross}}} \times 10{,}000.$$

### 1.5 Safe Read-Only `state/paper/*` Harvester

`harvest_live_paper_book_desires(state_dir)` safely inspects read-only JSON snapshots (`book_state.json`, `paper_book_state.json`, `latest.json`, `routing_plan.json`, `desires.json`, `targets.json`) under `state/paper/*`:

- Refuses symlinks, path-traversal escapes, malformed/NaN entries, and forbidden secret keys;
- Supports APEX `live_edge_book` (`open_positions`), `carry_book` (`sleeves.*.positions`), `multi_venue_router` (`tickets`), and generic `pod_desires` / `target_deltas`;
- Deterministically falls back to `build_offline_fixture_desires(as_of_ms)` when `state_dir` is absent or empty.

---

## 2. Subsystem 2 — Alpha-Decay Half-Life Optimal Urgency Scheduler (`AlphaDecayUrgencyScheduler`)

### 2.1 Empirical Sleeve Alpha Half-Lives

Each strategy family carries a calibrated empirical half-life $\tau_{1/2}$ (seconds) and exponential decay rate $\phi = \ln(2) / \tau_{1/2}$:

| Regime | Example APEX Sleeves | $\tau_{1/2}$ | Typical Residual Route |
|---|---|---|---|
| Ultra-fast microstructure / cascade | `H14` (5 s), `M1` (8 s), `O3` (12 s), `O2` (15 s) | 5–30 s | `IMMEDIATE_IOC` |
| Intraday / tactical | `S3` (30 m), `C243` (1 h), `asia_breakout` (2 h), `fast_hull` (3 h) | 30 m – 4 h | `PASSIVE_ALO_POST_ONLY` (or `ADAPTIVE_TWAP` if large impact) |
| Carry / funding / regime | `carry_sameday` (8 h), `funding_carry` (12 h), `frama_regime` (12 h) | 6–24 h | `PASSIVE_ALO_POST_ONLY` / `ADAPTIVE_TWAP` |
| Multi-day swing / structural | `trend_vt` (3 d), `G1` (7 d), `roc_reset` (10 d), `R2` (14 d) | 3–14 d | `DEFER_TO_CROSS_WINDOW` (unless large impact or risk reduction) |

When multiple alpha pods contribute to one asset's residual, the composite decay rate weights each pod by $|q_i| \cdot \max(1, \alpha_i)$ so fast high-conviction alpha is never throttled by slower pods:
$$\phi_{\text{eff}} = \frac{\sum_i |q_i| \max(1, \alpha_i) \phi_i}{\sum_i |q_i| \max(1, \alpha_i)}, \qquad \tau_{1/2,\text{eff}} = \frac{\ln 2}{\phi_{\text{eff}}}.$$

### 2.2 Closed-Form Gârleanu-Pedersen & Almgren-Chriss Routing

Given residual notional $N$, daily volatility $\sigma_{\text{daily}}$ ($\sigma_s^2 = \sigma_{\text{daily}}^2 / 86{,}400$), risk aversion $\gamma$, expected alpha $\alpha_0$ (bps), half-spread $s_{\text{half}}$, taker/maker fees $(f_{\text{taker}}, f_{\text{maker}})$, and marginal impact $\eta_{\text{bps}} = I_{\text{bps}}(N)$:

1. **Characteristic Almgren-Chriss trading speed ($\text{s}^{-1}$):**
   $$\kappa_{\text{AC}} = \sqrt{\frac{\gamma \sigma_s^2}{\Lambda_{\text{frac}}}}, \qquad \Lambda_{\text{frac}} = \frac{\max(0.5,\; f_{\text{taker}} + s_{\text{half}} + \eta_{\text{bps}})}{10{,}000}.$$
2. **Closed-form optimal execution horizon $T^*$ (seconds)** balancing exponential alpha decay $\frac{1}{2}\alpha_0 \phi T$ against temporary impact relief $c_0 \sqrt{T_{\text{ref}} / T}$:
   $$T^* = \operatorname{clip}\!\left(\left(\frac{c_0 \sqrt{T_{\text{ref}}}}{\max(1, \alpha_0)\,\phi}\right)^{2/3},\; 1\text{ s},\; T_{\max}\right).$$
3. **Alpha decay losses vs patience gains (bps):**
   - Passive ALO queue wait loss: $D_{\text{alo}} = \alpha_0 (1 - e^{-\phi W_{\text{alo}}})$ vs maker gain $G_{\text{alo}} = (f_{\text{taker}} - f_{\text{maker}}) + s_{\text{half}}$.
   - Cross-window deferral loss: $D_{\text{win}} = \alpha_0 (1 - e^{-\phi W_{\text{cross}}})$ vs expected internal cross gain $G_{\text{defer}} = p_{\text{cross}} (f_{\text{taker}} + s_{\text{half}} + \eta_{\text{bps}})$.
4. **Deterministic Routing Precedence:**
   - **Rule 0 (Unconditional Risk-Reduction Bypass):** `reduce_only=True` or `urgency_override in {"HALT", "FLATTEN", "STOP_EXIT", "RISK_REDUCTION"}` $\implies$ **`IMMEDIATE_IOC`**, `priority_rank = 0`, `bypassed_deferral = True`.
   - **Rule 1 (Fast Alpha Decay):** $\tau_{1/2} \le 120\text{ s}$ or $D_{\text{alo}} > G_{\text{alo}}$ $\implies$ **`IMMEDIATE_IOC`**, `priority_rank = 1`.
   - **Rule 2 (High Impact Slicing):** $\eta_{\text{bps}} \ge 4.0\text{ bp}$ or $N / \text{ADV} \ge 0.5\%$ $\implies$ **`ADAPTIVE_TWAP`**, `priority_rank = 2`, horizon $T^*$ and clamped slice count.
   - **Rule 3 (Slow Alpha Cross Deferral):** $\tau_{1/2} \ge 86{,}400\text{ s}$ and $D_{\text{win}} < G_{\text{defer}}$ $\implies$ **`DEFER_TO_CROSS_WINDOW`**, `priority_rank = 4`, window $W_{\text{cross}}$.
   - **Rule 4 (Passive Maker Capture):** Otherwise $\implies$ **`PASSIVE_ALO_POST_ONLY`**, `priority_rank = 3`.

---

## 3. Subsystem 3 — Netting Fragility & Factor Crowding Shield (`NettingFragilityMonitor`)

### 3.1 Gross-to-Net Netting Ratio & Effective Rank

Across active pods $p \in \{1,\dots,P\}$ and assets $a \in \{1,\dots,A\}$ with signed USD exposures $E_{p,a}$:

- Firm gross exposure: $G_{\text{firm}} = \sum_a \sum_p |E_{p,a}|$
- Firm net exposure: $N_{\text{firm}} = \sum_a \left|\sum_p E_{p,a}\right|$
- Gross-to-Net Netting Ratio: $R_{\text{G2N}} = G_{\text{firm}} / N_{\text{firm}}$ (`None` when $N_{\text{firm}} = 0 < G_{\text{firm}}$, representing infinite netting leverage)
- Net-to-Gross Alignment: $\rho_{\text{net}} = N_{\text{firm}} / G_{\text{firm}} \in [0, 1]$, Netting Benefit $= 1 - \rho_{\text{net}}$.

To detect **hidden-factor crowding collapse**, form:
1. Unit-normalized cross-pod exposure Gram matrix $M_{\text{exp}} = \hat{W}\hat{W}^\top \in \mathbb{R}^{P \times P}$ (captures BOTH same-side crowding AND opposite-side single-factor netting fragility, since opposite collinear vectors also yield rank 1); and/or
2. Cross-pod return correlation matrix $M_{\text{ret}} \in \mathbb{R}^{P \times P}$ from pod return time series.

Using a pure-Python **exact 80-digit Decimal Jacobi eigensolver**, obtain eigenvalues $\lambda_1 \ge \dots \ge \lambda_P \ge 0$ (failing closed on any PSD violation $\lambda_k < -10^{-6}$), normalize $p_k = \lambda_k / \sum_j \lambda_j$, and compute the **Roy & Vetterli (2007) Effective Rank**:

$$H = -\sum_{k: p_k > 0} p_k \ln(p_k), \qquad r_{\text{eff}} = \exp(H) \in [1, r_{\max}], \qquad \tilde{r}_{\text{eff}} = \frac{r_{\text{eff}}}{r_{\max}}, \qquad \pi_1 = \frac{\lambda_1}{\sum_j \lambda_j}.$$

When both exposure and return matrices are provided, the monitor conservatively selects the lower $\tilde{r}_{\text{eff}}$.

### 3.2 Crowding Collapse Alert State Machine

- **`NETTING_FRAGILITY_ALERT`** (Critical): $\tilde{r}_{\text{eff}} \le 0.45$, OR ($r_{\max} \ge 3$ and $r_{\text{eff}} \le 1.50$), OR $\pi_1 \ge 0.70$, OR ($R_{\text{G2N}} \ge 4.0$ with $\tilde{r}_{\text{eff}} \le 0.65$ or $\pi_1 \ge 0.55$).
- **`ELEVATED_CROWDING`** (Warning): not critical, and ($\tilde{r}_{\text{eff}} \le 0.70$, OR $\pi_1 \ge 0.50$, OR $R_{\text{G2N}} \ge 3.0$).
- **`GREEN`** (Healthy): orthogonal multi-pod diversity maintained.

### 3.3 Minimal-L2 Center Book Orthogonal Hedge Overlay

Given firm net asset exposures $e_{\text{net}} \in \mathbb{R}^A$, factor loading matrix $B \in \mathbb{R}^{F \times A}$, unintended net factor drift $d = B e_{\text{net}} \in \mathbb{R}^F$, excess drift beyond deadband $d_{\text{excess}}$, and hedge instrument loadings $B_H \in \mathbb{R}^{F \times M}$:

Solve the exact minimum-L2-norm neutralization problem:
$$h^* = \arg\min_{h \in \mathbb{R}^M} \|h\|_2^2 \quad \text{subject to } B_H h = -d_{\text{excess}} \text{ (projected onto } \operatorname{col}(B_H)\text{)}.$$

Using exact Jacobi eigendecomposition of the symmetric Gram matrix $B_H B_H^\top = V \operatorname{diag}(\mu) V^\top$, the closed-form **Moore-Penrose pseudoinverse** solution is:
$$h^* = -B_H^\top V \operatorname{diag}(\mu^+) V^\top d_{\text{excess}}, \qquad \mu_k^+ = \begin{cases} 1 / \mu_k & \mu_k > 10^{-12} \mu_{\max} \\ 0 & \text{otherwise.} \end{cases}$$

Properties proven by construction:
- **Zero Alpha Distortion:** $h^* \in \operatorname{row}(B_H) = \ker(B_H)^\perp$, so for every factor-neutral pod alpha vector $u \in \ker(B_H)$, $u^\top h^* \equiv 0$. Individual pod positions and attributions are untouched; hedge legs sit in `pod_id = "CENTER_BOOK_HEDGE_OVERLAY"`.
- **Exact Factor Neutralization:** When $B_H$ has full row rank and no caps bind, $d_{\text{after}} = d + B_H h^* = 0$ (100% L2 drift reduction).
- **Pure Risk Reduction Under Caps:** When per-asset hedge notional caps bind, clipped hedges are rescaled by exact optimal step $\theta^* = \operatorname{clip}(-d^\top (B_H h_{\text{clip}}) / \|B_H h_{\text{clip}}\|_2^2,\; 0,\; 1)$, guaranteeing $\|d_{\text{after}}\|_2 \le \|d\|_2$.

---

## 4. Control Center `v21.12.0` Canonical Snapshot Contract

`build_center_book_snapshot(state_dir=None, pod_desires=None)` emits a deterministic, viewer-safe JSON object:

| Field | Type | Contract |
|---|---|---|
| `schema` | `str` | Fixed `"apex.center_book_netter.v1"` |
| `control_center_target` | `str` | Fixed `"v21.12.0"` |
| `paper_shadow_only` | `bool` | Always `True` |
| `live_order_capable` | `bool` | Always `False` |
| `execution_mode` | `str` | Always `"PAPER_SHADOW_ONLY"` |
| `three_plane_isolated` | `bool` | Always `True` |
| `viewer_safe` | `bool` | Always `True` (zero secrets, masked `0x` addresses, no raw host paths) |
| `as_of_ms` | `int` | Explicit or deterministic fixture UTC epoch ms |
| `data_source` | `str` | `"CALLER_SUPPLIED"`, `"LIVE_PAPER_STATE"`, or `"OFFLINE_FIXTURE"` |
| `summary` | `dict` | Firm KPIs: gross/crossed/residual notionals, crossing efficiency, savings (USD & bps), conservation error (`"0"`), route counts, crowding alert, effective rank, hedge drift reduction |
| `asset_netting` | `list[dict]` | Per-`(venue, asset)` exact crossing, cost & conservation breakdown |
| `internal_cross_ledger` | `list[dict]` | Pairwise fair-mid internal cross records (`buyer_pod`, `seller_pod`, `qty`, `saved_cost_usd`) |
| `pod_attribution` | `list[dict]` | Per-pod exact `internal_filled_qty + external_residual_qty == desired_qty` records |
| `external_residual_orders` | `list[dict]` | Urgency-routed external residual orders sorted by `priority_rank` (risk reductions first) |
| `netting_fragility` | `dict` | Gross-to-net ratio, eigenvalues, effective rank, normalized effective rank, alert state & reasons |
| `orthogonal_hedge_overlay` | `dict` | Minimal-L2 hedge legs, before/after factor drift L2 norm, `pure_risk_reduction_verified` |
| `rejected_inputs` | `list[dict]` | Any malformed/rejected harvested entries (fail-closed transparency, scrubbed of secrets) |
| `snapshot_sha256` | `str` | Canonical SHA-256 hex digest verified via `verify_center_book_snapshot()` (`hmac.compare_digest`) |
