# Intafaced Exchange House Market-Making Engine Specification

Status: Pending review (`order_path = "paper"` strictly enforced; zero live endpoints, zero network I/O, zero disk I/O).
Governing rules: `docs/GROUND_TRUTH.md` (§0.1–§0.3, §1, §4, §6), `docs/pending/INTAFACED_ADAPTER_SPEC.md`, `apex/desk/intafaced_adapter.py`, `apex/desk/venue_spine.py`, and `docs/INTAFACED_APEX.md` (§4–§7).

---

## 1. Purpose, Scope & Safety Posture

This specification defines APEX's institutional multi-asset house market-making brain (`apex/desk/intafaced_mm_engine.py`) designed to sit purely above APEX's decoupled Intafaced venue adapter (`apex/desk/intafaced_adapter.py`).

- **Strict offline & paper posture:** Every component is pure Python stdlib + NumPy with **zero** network I/O, **zero** disk I/O, **zero** wall-clock reads (`time.time()`), and **zero** imports of external Intafaced packages. `MarketMakerConfig.order_path` defaults to `"paper"` and refuses `"live"` with `PermissionError`.
- **Governance & conflict gates (not waived by code):** Per `docs/INTAFACED_APEX.md` (§5 R7–R8, §6 C1–C7, §7 L1–L9), house counterparty liquidity provision remains strictly offline/paper until custody posture, customer disclosures, legal sign-off, and explicit owner authorization are granted.
- **Deterministic & JSON-safe:** Identical inputs produce bit-for-bit identical quote ladders, toxicity readings, hedge signals, SLA scorecards, and PnL attribution. All public telemetry/report dictionaries serialize cleanly to standard JSON (no `NaN` or `±Inf`).
- **Clock domains (`GROUND_TRUTH.md` §0.2):** Exchange event timestamps (`event_ms`, UTC epoch milliseconds) are strictly causal and monotonic in simulation. Decisions at step $t$ consume only market observations and flow available at or before $t$.

---

## 2. Notation, Units & Sign Conventions

Let the quoted universe consist of $N \ge 1$ perpetual/spot instruments indexed by $i \in \{1, \dots, N\}$:

| Symbol | Quantity | Units | Sign / Domain |
|---|---|---|---|
| $s_i$ | Internal Intafaced mid price | USD / $\text{base}_i$ | $s_i > 0$ |
| $B_i, A_i$ | Intafaced top-of-book best bid / ask | USD / $\text{base}_i$ | $0 < B_i < A_i$ |
| $s_i^{\text{ext}}$ | External lead-venue reference mid (e.g. Binance USD-M / Hyperliquid) | USD / $\text{base}_i$ | $s_i^{\text{ext}} > 0$ |
| $\Delta_i, \ell_i$ | Exchange tick size and lot size | USD / $\text{base}_i$, $\text{base}_i$ | $\Delta_i > 0, \ell_i > 0$ |
| $M_i$ | Exchange minimum order notional | USD | $M_i \ge 0$ (default $10) |
| $q_i$ | Signed house inventory in asset $i$ | $\text{base}_i$ | $q_i > 0$ house long; $q_i < 0$ house short |
| $Q_i^{\$}$ | Signed inventory notional ($q_i s_i$) | USD | $\mathbb{R}$ |
| $\sigma_i$ | Price-space volatility over unit horizon ($\sigma_i = \sigma_i^{\text{rel}} s_i$) | $(\text{USD} / \text{base}_i) / \sqrt{\tau}$ | $\sigma_i \ge 0$ |
| $\sigma_i^{\text{rel}}$ | Dimensionless return volatility over unit horizon | dimensionless / $\sqrt{\tau}$ | $\sigma_i^{\text{rel}} \ge 0$ |
| $\beta_{ij}$ | Cross-asset return correlation / coupling coefficient | dimensionless | $\beta_{ij} \in [-1, 1]$, $\beta_{ii} = 1$ |
| $\gamma$ | CARA absolute risk aversion on terminal USD wealth | $\text{USD}^{-1}$ | $\gamma > 0$ |
| $\tau$ | Effective inventory risk horizon | time units | $\tau > 0$ |
| $\kappa_i$ | Order-book liquidity arrival intensity decay for asset $i$ | $(\text{USD} / \text{base}_i)^{-1}$ | $\kappa_i > 0$ |
| $f_{\text{maker}, i}$ | Intafaced maker fee rate (positive = fee, negative = rebate) | basis points (bp) | $\mathbb{R}$ |

---

## 3. Multi-Asset Avellaneda-Stoikov / Guéant-Lehalle-Tapia Quoting Model

### 3.1 Multi-Asset Covariance & Optimal Reservation Price

Under multi-asset Brownian mid-price dynamics $d\mathbf{S}_t = \Sigma^{1/2} d\mathbf{W}_t$ with price covariance matrix
$$\Sigma_{ij} = \beta_{ij} \sigma_i \sigma_j \qquad (\beta_{ii} = 1,\; \beta_{ij} \in [-1, 1]),$$
a CARA market maker with utility $U(W_T) = -e^{-\gamma W_T}$ holding inventory vector $\mathbf{q} \in \mathbb{R}^N$ over horizon $\tau > 0$ assigns certainty-equivalent value
$$V(\mathbf{q}, \mathbf{s}_0) = \mathbf{q}^\top \mathbf{s}_0 - \frac{1}{2}\gamma \tau \, \mathbf{q}^\top \Sigma \mathbf{q}.$$

Differentiating with respect to $q_i$ yields the exact multi-asset optimal reservation (indifference) price:
$$r_i^{\text{raw}} = s_{i,0} - q_i \gamma \sigma_i^2 \tau - \sum_{j \ne i} \beta_{ij} q_j \gamma \sigma_i \sigma_j \tau$$

where the optional external-venue anchor blends internal and external mid prices:
$$b_i = s_i^{\text{ext}} - s_i, \qquad s_{i,0} = s_i + w_{\text{ext}} b_i, \qquad w_{\text{ext}} \in [0, 1].$$
When $w_{\text{ext}} = 0$ or $s_i^{\text{ext}} = s_i$, $s_{i,0} = s_i$ identically and:
$$r_i = s_i - q_i \gamma \sigma_i^2 \tau - \sum_{j \ne i} \beta_{ij} q_j \gamma \sigma_i \sigma_j \tau.$$

**Dimensional verification:**
- $[q_i \gamma \sigma_i^2 \tau] = \text{base}_i \cdot \text{USD}^{-1} \cdot (\text{USD}/\text{base}_i)^2 = \text{USD}/\text{base}_i = [s_i]$.
- $[\beta_{ij} q_j \gamma \sigma_i \sigma_j \tau] = 1 \cdot \text{base}_j \cdot \text{USD}^{-1} \cdot (\text{USD}/\text{base}_i) \cdot (\text{USD}/\text{base}_j) = \text{USD}/\text{base}_i = [s_i]$.

**Monotonicity properties:**
- $\partial r_i / \partial q_i = -\gamma \sigma_i^2 \tau < 0$: longer own inventory strictly lowers $r_i$ (lowering both bid and ask quotes to encourage selling and discourage buying).
- $\partial r_i / \partial q_j = -\beta_{ij} \gamma \sigma_i \sigma_j \tau$: holding long inventory in a positively correlated asset ($\beta_{ij} > 0$) lowers $r_i$ (cross-asset risk propagation); holding a negatively correlated asset ($\beta_{ij} < 0$) raises $r_i$ (natural portfolio offset).

**Skew safety clamp:** To prevent non-positive or pathological reservation prices under volatility spikes, raw total skew $\text{skew}_{i,\text{raw}} = q_i \gamma \sigma_i^2 \tau + \sum_{j \ne i} \beta_{ij} q_j \gamma \sigma_i \sigma_j \tau$ is bounded symmetrically:
$$\text{skew}_i = \operatorname{clip}\!\left(\text{skew}_{i,\text{raw}},\; -\alpha_{\text{skew}} s_{i,0},\; +\alpha_{\text{skew}} s_{i,0}\right), \qquad r_i = s_{i,0} - \text{skew}_i.$$

### 3.2 Optimal Half-Spread & Minimum Tick/Fee Floor

The Guéant-Lehalle-Tapia / Avellaneda-Stoikov optimal half-spread is:
$$\delta_{i,\text{AS}} = \frac{1}{2}\gamma \sigma_i^2 \tau + \frac{1}{\gamma} \ln\!\left(1 + \frac{\gamma}{\kappa_i}\right).$$

Incorporating maker fee/rebate economics, Toxicity Shield widening $m_{\text{tox},i} \ge 1$, external basis padding $c_{\text{basis}} |s_i^{\text{ext}} - s_i|$, and the hard tick + configured minimum half-spread + positive-fee floor:
$$\delta_{i,\text{floor}} = \max\!\left(\Delta_i,\; \left(\text{min\_half\_spread\_bp}_i + \max(0, f_{\text{maker},i})\right) \cdot 10^{-4} \cdot s_{i,0}\right)$$
$$\delta_{i,\text{base}} = \max\!\left(0,\; \delta_{i,\text{AS}} + f_{\text{maker},i} \cdot 10^{-4} \cdot s_{i,0}\right)$$
$$\delta_{i,1} = \max\!\left(\delta_{i,\text{floor}},\; \delta_{i,\text{base}} \cdot m_{\text{tox},i} + c_{\text{basis}} |s_i^{\text{ext}} - s_i|\right).$$

Note that even if a venue pays a negative maker fee (rebate), $\delta_{i,1} \ge \delta_{i,\text{floor}} \ge \Delta_i$ always holds.

### 3.3 Multi-Level Quote Ladder (L1 / L2 / L3) & Post-Only Crossing Guard

Given $L$ ladder levels (default $L = 3$: L1, L2, L3) with strictly increasing half-spread multipliers $1 = a_1 < a_2 < \dots < a_L$ (default `(1.0, 1.75, 2.75)`) and size multipliers $w_1, \dots, w_L > 0$ (default `(1.0, 1.5, 2.0)`):

$$p_{i,k}^{\text{bid,raw}} = r_i - a_k \delta_{i,1}, \qquad p_{i,k}^{\text{ask,raw}} = r_i + a_k \delta_{i,1}.$$

**Exact Decimal tick & lot quantization (`GROUND_TRUTH.md` §0.2):**
Using exact `Decimal` integer tick arithmetic (`_ticks_floor` for bids, `_ticks_ceil` for asks):
1. Touch bounds for post-only (ALO) non-crossing:
   $$k_{i,\text{bid}}^{\max} = \begin{cases} \lfloor A_i / \Delta_i \rfloor - 1 & \text{if } A_i \text{ given} \\ \lfloor (s_i - 0.5\Delta_i)/\Delta_i \rfloor & \text{otherwise} \end{cases}, \qquad k_{i,\text{ask}}^{\min} = \begin{cases} \lceil B_i / \Delta_i \rceil + 1 & \text{if } B_i \text{ given} \\ \lceil (s_i + 0.5\Delta_i)/\Delta_i \rceil & \text{otherwise} \end{cases}.$$
2. L1 ticks:
   $$k_{i,1}^{\text{bid}} = \max\!\left(1,\; \min\!\left(\lfloor p_{i,1}^{\text{bid,raw}} / \Delta_i \rfloor,\; k_{i,\text{bid}}^{\max}\right)\right), \qquad k_{i,1}^{\text{ask}} = \max\!\left(2,\; \max\!\left(\lceil p_{i,1}^{\text{ask,raw}} / \Delta_i \rceil,\; k_{i,\text{ask}}^{\min}\right)\right).$$
   If $k_{i,1}^{\text{bid}} \ge k_{i,1}^{\text{ask}}$, enforce strict separation $k_{i,1}^{\text{bid}} < k_{i,1}^{\text{ask}}$ without breaching touch bounds.
3. Deeper levels ($k = 2, \dots, L$):
   $$k_{i,k}^{\text{bid}} = \min\!\left(\lfloor p_{i,k}^{\text{bid,raw}} / \Delta_i \rfloor,\; k_{i,k-1}^{\text{bid}} - 1\right), \qquad k_{i,k}^{\text{ask}} = \max\!\left(\lceil p_{i,k}^{\text{ask,raw}} / \Delta_i \rceil,\; k_{i,k-1}^{\text{ask}} + 1\right).$$
   Levels with $k_{i,k}^{\text{bid}} < 1$ are omitted.
4. Resulting hard post-only invariants:
   $$0 < p_{i,L}^{\text{bid}} < \dots < p_{i,1}^{\text{bid}} < A_i, \qquad B_i < p_{i,1}^{\text{ask}} < \dots < p_{i,L}^{\text{ask}}, \qquad p_{i,1}^{\text{bid}} < p_{i,1}^{\text{ask}}.$$
5. Lot rounding: $\text{qty}_{i,k} = \lfloor (\text{notional}_{i,k} / p_{i,k}) / \ell_i \rfloor \cdot \ell_i$. Opening levels with $\text{qty}_{i,k} \cdot p_{i,k} < M_i$ are omitted. Reduce-only levels have cumulative ladder quantity capped at $\lfloor |q_i| / \ell_i \rfloor \cdot \ell_i$ so fills can never flip the position past flat.

---

## 4. Cross-Asset Beta Hedge Signal

Let $h$ denote the designated primary liquid hedge asset (e.g., `BTC`). From the same covariance matrix $\Sigma_{ij} = \beta_{ij} \sigma_i \sigma_j$, the minimum-variance regression beta of asset $i$ onto hedge asset $h$ in return space is:
$$\beta^{\text{ret}}_{i \to h} = \beta_{ih} \frac{\sigma_i^{\text{rel}}}{\sigma_h^{\text{rel}}} = \beta_{ih} \frac{\sigma_i / s_i}{\sigma_h / s_h} \quad (\text{with } \beta^{\text{ret}}_{h \to h} = 1).$$

Each asset $i$'s hedge-asset-equivalent dollar delta is $D^{\beta}_{i \to h} = \beta^{\text{ret}}_{i \to h} (q_i s_i)$, and the portfolio's aggregate beta-adjusted delta in hedge-asset USD is:
$$\Delta^{\text{port}}_{\beta} = \sum_{i=1}^{N} \beta^{\text{ret}}_{i \to h} (q_i s_i).$$

- **Warehouse deadband:** Inside $|\Delta^{\text{port}}_{\beta}| \le B_{\text{beta}}^{\$}$, no portfolio beta hedge is triggered (avoiding external taker churn on mean-reverting flow).
- **Portfolio beta hedge trigger:** When $|\Delta^{\text{port}}_{\beta}| > B_{\text{beta}}^{\$}$, emit a hedge target order in hedge asset $h$:
  - $\Delta^{\text{port}}_{\beta} > B_{\text{beta}}^{\$}$ (portfolio net beta-long) $\implies$ **SELL** hedge asset $h$ of notional $\min(\Delta^{\text{port}}_{\beta} - B_{\text{beta}}^{\$},\; C_{\max}^{\$})$.
  - $\Delta^{\text{port}}_{\beta} < -B_{\text{beta}}^{\$}$ (portfolio net beta-short) $\implies$ **BUY** hedge asset $h$ of notional $\min(|\Delta^{\text{port}}_{\beta}| - B_{\text{beta}}^{\$},\; C_{\max}^{\$})$.
- **Direct idiosyncratic excess hedge:** Independently, if any asset $i$'s own inventory notional $|q_i s_i|$ breaches its direct hedge band $B_{i,\text{direct}}^{\$}$ (and is not already neutralized by the beta hedge), a direct per-asset hedge order is emitted within remaining `max_hedge_notional_usd` capacity.

---

## 5. Toxicity & Adverse-Selection Shield (`ToxicityShield`)

All calculations are strictly causal (using only data $\le t$).

### 5.1 External Reference Lead-Lag Dislocation

At step $t$ for symbol $i$, given Intafaced mid $s_{i,t}$ and external lead-venue mid $s_{i,t}^{\text{ext}}$:
$$d_{i,t} = \frac{s_{i,t}^{\text{ext}} - s_{i,t}}{s_{i,t}} \cdot 10^4 \quad (\text{bp}), \qquad j_{i,t}^{\text{ext}} = \begin{cases} \frac{s_{i,t}^{\text{ext}} - s_{i,t-1}^{\text{ext}}}{s_{i,t-1}^{\text{ext}}} \cdot 10^4 & t > 0 \\ 0 & t = 0 \end{cases}.$$

Sign meaning:
- $d_{i,t} > 0$: External lead venue trades **above** Intafaced $\implies$ resting Intafaced **ASKS** are stale and vulnerable to informed buyers.
- $d_{i,t} < 0$: External lead venue trades **below** Intafaced $\implies$ resting Intafaced **BIDS** are stale and vulnerable to informed sellers.

### 5.2 Rolling Trade-Imbalance / VPIN Component

Maintain a causal rolling window $W_t$ of the last $W$ volume buckets $(V_{i,k}^+, V_{i,k}^-)$ (aggressor buy and sell volumes observed $\le t$):
$$V_{\text{tot}} = \sum_{k \in W_t} (V_{i,k}^+ + V_{i,k}^-), \qquad \text{VPIN}_{i,t} = \frac{\sum_{k \in W_t} |V_{i,k}^+ - V_{i,k}^-|}{V_{\text{tot}} + \epsilon} \in [0, 1],$$
$$\text{OFI}_{i,t} = \frac{\sum_{k \in W_t} (V_{i,k}^+ - V_{i,k}^-)}{V_{\text{tot}} + \epsilon} \in [-1, 1], \qquad c_{\text{vol}} = \min\!\left(1,\; \frac{V_{\text{tot}}}{V_{\min}}\right).$$

### 5.3 Combined Toxicity Score, Spread Widening & Quote Pulls

Normalized components:
$$u_{\text{ll}} = \operatorname{clip}\!\left(\frac{|d_{i,t}|}{d_{\text{halt}}},\; 0,\; 1\right), \qquad u_{\text{vpin}} = \operatorname{clip}\!\left(\text{VPIN}_{i,t} \cdot c_{\text{vol}},\; 0,\; 1\right).$$

Combined bounded toxicity score:
$$\theta_{i,t} = \operatorname{clip}\!\left(\max\!\left(\frac{w_{\text{ll}} u_{\text{ll}} + w_{\text{vpin}} u_{\text{vpin}}}{w_{\text{ll}} + w_{\text{vpin}}},\; u_{\text{ll}}\right),\; 0,\; 1\right) \in [0, 1].$$

Smooth monotonic spread multiplier:
$$m_{\text{tox},i,t} = 1 + c_{\text{widen}} \cdot (\theta_{i,t})^{p} \ge 1.0.$$

Directional and full pull logic (when shield is enabled):
1. **Fail-closed full halt (`pull_bid = True`, `pull_ask = True`, `halt_reason != None`):**
   - Non-finite or non-positive $s_{i,t}$ or $s_{i,t}^{\text{ext}}$ (`halt_reason = "invalid_market_data"`).
   - $|d_{i,t}| \ge d_{\text{halt}}$ (`halt_reason = "lead_lag_extreme_jump"`).
   - $\theta_{i,t} \ge \theta_{\text{halt}}$ (`halt_reason = "toxicity_cutoff_breach"`).
2. **One-sided protective pull (`halt_reason = None`):**
   - `pull_ask = True` if $d_{i,t} \ge d_{\text{pull}}$ (external up-jump makes ask stale) OR ($u_{\text{vpin}} \ge \text{VPIN}_{\text{pull}}$ and $\text{OFI}_{i,t} \ge \text{OFI}_{\text{pull}}$).
   - `pull_bid = True` if $d_{i,t} \le -d_{\text{pull}}$ (external down-jump makes bid stale) OR ($u_{\text{vpin}} \ge \text{VPIN}_{\text{pull}}$ and $\text{OFI}_{i,t} \le -\text{OFI}_{\text{pull}}$).

When `ToxicityConfig.enabled = False`, the shield returns neutral outputs (`spread_multiplier = 1.0`, `pull_bid = False`, `pull_ask = False`, `halt_reason = None`) while still recording raw diagnostics (`lead_lag_bp`, `vpin`) for A/B attribution testing.

---

## 6. Exchange MM SLA Compliance & Rebate Projection (`SLAComplianceTracker`)

At each step $t$ with time weight $\Delta t_t > 0$ (default $1.0\text{ s}$) for symbol $i$:
- **Two-sided presence:** $\mathbb{I}^{\text{2s}}_{i,t} = \mathbb{I}(p_{i,1}^{\text{bid}} \text{ exists} \land p_{i,1}^{\text{ask}} \text{ exists} \land p_{i,1}^{\text{bid}} < p_{i,1}^{\text{ask}})$.
- **Top-of-book quoted spread (bp):** $S_{i,t}^{\text{bp}} = \frac{p_{i,1}^{\text{ask}} - p_{i,1}^{\text{bid}}}{s_{i,t}} \cdot 10^4$ when $\mathbb{I}^{\text{2s}}_{i,t} = 1$.
- **Top-of-book balanced depth (USD):** $D_{i,t}^{\text{top}} = \min(D_{i,t}^{\text{bid},1},\; D_{i,t}^{\text{ask},1})$ when $\mathbb{I}^{\text{2s}}_{i,t} = 1$, else $0$.
- **Qualifying SLA step:** $\mathbb{I}^{\text{qual}}_{i,t} = \mathbb{I}^{\text{2s}}_{i,t} \land (S_{i,t}^{\text{bp}} \le S_{\max}^{\text{bp}}) \land (D_{i,t}^{\text{top}} \ge D_{\min}^{\$})$.

Aggregate per-symbol SLA metrics:
$$\text{TwoSidedUptime}_i = 100 \cdot \frac{\sum_t \Delta t_t \mathbb{I}^{\text{2s}}_{i,t}}{\sum_t \Delta t_t}, \qquad \text{QualifyingUptime}_i = 100 \cdot \frac{\sum_t \Delta t_t \mathbb{I}^{\text{qual}}_{i,t}}{\sum_t \Delta t_t},$$
$$\overline{S}_i^{\text{bp}} = \frac{\sum_t \Delta t_t \mathbb{I}^{\text{2s}}_{i,t} S_{i,t}^{\text{bp}}}{\sum_t \Delta t_t \mathbb{I}^{\text{2s}}_{i,t}}, \qquad \overline{D}_i^{\text{top}} = \frac{\sum_t \Delta t_t D_{i,t}^{\text{top}}}{\sum_t \Delta t_t}.$$

**SLA pass rule per symbol:**
$$\text{SLA\_Pass}_i \iff \left(\text{TwoSidedUptime}_i \ge U_{\min}\right) \land \left(\overline{S}_i^{\text{bp}} \le S_{\max}^{\text{bp}}\right) \land \left(\overline{D}_i^{\text{top}} \ge D_{\min}^{\$}\right).$$

**Maker rebate tier projection:**
Let $V_i^{\text{maker}}$ be realized maker notional volume on symbol $i$ and $V_{\text{total}}^{\text{maker}} = \sum_i V_i^{\text{maker}}$. Tiers $\{(V^{(m)}, r_{\text{bp}}^{(m)})\}$ are sorted ascending by volume threshold. If $\text{SLA\_Pass}_i$ is `True`, symbol $i$ qualifies for the highest tier $m^*$ with $V_{\text{total}}^{\text{maker}} \ge V^{(m^*)}$ (earning $r_{\text{bp}}^{(m^*)}$); if $\text{SLA\_Pass}_i$ is `False`, symbol $i$ drops to `sla_miss_rebate_bp` (default `0.0` bp). Realized session rebate USD is $V_i^{\text{maker}} \cdot r_{i,\text{achieved}} \cdot 10^{-4}$, and annualized/window-projected rebate scales by $(\text{projection\_window\_days} \cdot 86400) / \sum_t \Delta t_t$.

---

## 7. Hard Risk Circuit Breakers & Kill Gate (`GROUND_TRUTH.md` §4)

Risk gates can **only** remove or reduce risk; reductions are never blocked.

| Circuit Breaker | Trigger Condition | Mode | Immediate Action |
|---|---|---|---|
| **Per-Asset Inventory Cap** | $q_i \ge Q_{i,\max}$ or $q_i s_i \ge Q_{i,\max}^{\$}$ (long); symmetric for short | `REDUCE_ONLY` (asset $i$) | Block opening side (no bids when max long; no asks when max short). Allow reducing side tagged `reduce_only=True`, total ladder qty capped at $|q_i|$. |
| **Portfolio Gross Cap** | $\sum_i |q_i s_i| \ge G_{\max}^{\$}$ | `REDUCE_ONLY` (portfolio) | Block all risk-increasing quotes across all assets (flat assets quote neither side; long assets ask-only; short assets bid-only). |
| **Portfolio Net Delta Cap** | $\sum_i q_i s_i \ge D_{\max}^{\$}$ (or $\le -D_{\max}^{\$}$) | `REDUCE_ONLY` (portfolio) | If net delta $\ge +D_{\max}^{\$}$, block ALL bids portfolio-wide and allow asks; if $\le -D_{\max}^{\$}$, block ALL asks portfolio-wide and allow bids. |
| **Rolling Session Drawdown Halt** | $E_{\text{peak},t} - E_t \ge \text{DD}_{\max}^{\$}$ OR $(E_{\text{peak},t} - E_t)/E_{\text{peak},t} \ge \text{DD}_{\max}^{\%}$ | `FLATTEN` (sticky) | Immediately pull **all** resting quotes across **all** assets (`bids = ()`, `asks = ()`), emit reduce-only flatten orders for all open inventory, call `adapter.flatten(...)` if attached, and remain sticky halted until explicit `reset_drawdown_halt()`. |

---

## 8. Integration Contract with `apex/desk/intafaced_adapter.py` (`GROUND_TRUTH.md` §0.3)

### 8.1 Boundary & Adapter Classes

`apex/desk/intafaced_adapter.py` defines the OMS transport and venue boundary:
- `FakeIntafacedExchange` (`IntafacedTransport`): exact Decimal tick/lot validation, ALO touch-cross rejection, partial fills, cloid deduplication, and fault injection.
- `IntafacedVenueAdapter` (`MultiVenueAdapter`): V02 idempotent client IDs (`ifx-<32hex>`), `SentJournal` pre-send durability, `VenueHealth` (`UP`, `DEGRADED`, `HALTED`) gating, `halt()`, and `flatten()`.

To preserve `apex/desk/intafaced_mm_engine.py`'s **zero disk I/O** mandate without modifying `apex/desk/intafaced_adapter.py`, `intafaced_mm_engine.py` provides:
- `InMemorySentJournal(IntafacedSentJournal)`: stores V02 intent/outcome records strictly in memory with identical lookup-before-resend semantics.
- `SimulatedIntafacedAdapter(IntafacedVenueAdapter)`: binds `FakeIntafacedExchange` + `InMemorySentJournal` strictly in `order_path = "paper"`.

`run_house_mm_simulation(market_tape, config, sla_target, adapter=None)` supports:
1. `adapter=None`: standalone deterministic multi-level price-time fill simulator (zero external dependencies).
2. `adapter=SimulatedIntafacedAdapter(...)` or any `IntafacedVenueAdapter`: cancels prior cycle quotes, checks `adapter.health()`, posts every L1/L2/L3 quote via `adapter.submit_order(..., post_only=True, tif="ALO")` with deterministic `(cycle_id, coin, leg)` cloids, applies incoming tape taker flow through `adapter.transport.apply_taker_flow(...)`, reconciles fills via `adapter.fills(...)`, and invokes `adapter.flatten(...)` on drawdown kill-gate trips.

### 8.2 Crash, Disconnect & Failure-Mode Invariants

- **Order lifecycle & cancel/replace:** Every quoting step advances the cycle revision so replacement orders receive fresh deterministic cloids (`b-L1`, `a-L1`, ...). Prior open quotes are cancelled before new levels are submitted; any partial fills occurring prior to cancel ack are reconciled from `adapter.fills()` before updating inventory.
- **Health degradation / halt propagation:** If `adapter.health() != VenueHealth.UP`, opening quotes (`reduce_only=False`) are suppressed by both the quoter and `IntafacedVenueAdapter.submit_order`; only cancels, `reduce_only=True` risk reductions, and `flatten()` execute.
- **Sequence & stale-book hygiene:** `SimulatedIntafacedAdapter.sync_market_snapshot` updates simulated exchange books atomically across multi-asset snapshots while honoring `VenueHealth.HALTED` and real injected faults.

---

## 9. Deterministic PnL Attribution & Causal Verification

For every maker fill $f$ at step $t$ with signed quantity $\Delta q_f$ ($>0$ buy, $<0$ sell), fill price $p_f$, contemporaneous Intafaced mid $m_t$, and maker fee $\text{fee}_f$:
1. **Spread Capture:** $\text{SpreadCapture}_f = \Delta q_f (m_t - p_f)$.
2. **Inventory Mark-to-Market:** $\text{InventoryMTM}_t = \sum_i q_{i,t-1} (m_{i,t} - m_{i,t-1})$.
3. **Maker Fees:** $\text{MakerFees} = \sum_f \text{fee}_f$.
4. **External Hedge Costs:** For each external hedge order of signed quantity $\Delta q_h$ executed at slipped price $p_h$ with taker fee $\text{fee}_h$, $\text{HedgeCost}_h = -\Delta q_h (m_t - p_h) + \text{fee}_h \ge 0$.
5. **Exact Accounting Identity:**
   $$\text{TotalPnL}_{\text{ex-rebates}} = \text{Cash}_T + \sum_i q_{i,T} m_{i,T} \equiv \text{SpreadCapture} + \text{InventoryMTM} - \text{MakerFees} - \text{HedgeCosts}.$$
6. **Post-Hoc Adverse-Selection Markout (diagnostic only; never fed back into quoting):**
   $$\text{Markout}_f(H) = \Delta q_f \cdot (m_{\min(t+H, T-1)} - m_t).$$
   Negative markout indicates fills adversely selected by informed flow.
7. **Causal Lookahead Invariance (`GROUND_TRUTH.md` §6.5):** Scrambling or mutating `market_tape[k:]` MUST leave every quote ladder, toxicity reading, hedge signal, SLA step record, and fill for all steps $t < k$ bit-for-bit identical.
