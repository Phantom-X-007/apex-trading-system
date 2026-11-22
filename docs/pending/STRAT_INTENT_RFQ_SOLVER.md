# Institutional DeFi Intent-Solver, Dutch-Auction & Cross-Chain Bridge Fast-Fill RFQ Pricing Engine (Edge #10)

**Module:** `apex/strategies/intent_rfq_solver.py`
**Test Suite:** `tests/test_intent_rfq_solver.py`
**Status:** Offline Research & Simulation Spec — **PENDING REGISTRATION** (lives in `docs/pending/`; NOT yet merged into `docs/HL_EDGE.md` or `apex/trials.py`)
**Compliance:** Strictly adheres to `docs/GROUND_TRUTH.md` (§0, §1, §5, §6) and `AGENTS.md`

---

## 0. Strategy Thesis, Institutional Context & Safety Boundary

### 0.1 Why Intent Solvers & Bridge Relayers Are Structural 2025–2026 Alpha
Modern DeFi orderflow has migrated away from passive AMM pools toward **intent-based execution networks** (UniswapX, 1inch Fusion+, CoW Protocol) and **fast-fill cross-chain bridge auctions** (Across, Relay, Circle CCTP). Rather than competing in toxic public-mempool latency races or bearing passive AMM impermanent loss (LVR), a solver acts as an **on-demand principal liquidity provider** who:

1. **Captures decaying Dutch-auction surplus** against deep, instantaneously hedgeable CEX/Hyperliquid perp liquidity (`4.5 bp` base-tier taker fee per `docs/GROUND_TRUTH.md` §1.1), solving an explicit optimal-stopping problem over competing-solver arrival hazards rather than naively filling at break-even or waiting until expiry.
2. **Earns high-velocity working-capital yield on cross-chain fast fills** by advancing liquid USDC/ETH on destination L2s (Arbitrum, Base, Optimism, HyperEVM) for `5–25 bp` instant relayer fees while canonical settlement repays principal in `0.25–4.0` hours, strictly gated by annualized working-capital ROE net of cost of capital, destination gas, canonical rebalance friction, and finality/reorg risk haircuts.
3. **Filters adverse selection causally at the RFQ layer** by scoring each incoming originator strictly on past realized 30-second markouts (`fill_ts_s <= current_ts_s`, and `markout_ts_s <= current_ts_s` in stream replay), order-size-to-depth footprint, and volatility burst regime — quoting tight on benign retail flow while widening or rejecting toxic informed arbitrageurs.

### 0.2 Strictly Offline Simulation Boundary
`apex/strategies/intent_rfq_solver.py` is a **pure deterministic mathematical & causal stream replay library** (`Python stdlib + numpy` only):
- Zero network calls, zero RPC/HTTP/WebSocket clients, zero wallet/signing/private-key handling, zero filesystem I/O, zero wall-clock reads.
- Every execution calculation walks a **finite-depth L2 order book** — NEVER mid-price fills (`docs/GROUND_TRUTH.md` §6.2).
- Every exported record and summary dictionary is strictly JSON-safe (`allow_nan=False`).
- Any future transition to live shadow or production solver execution requires formal `docs/HL_EDGE.md` registration, clearing `docs/GROUND_TRUTH.md` §5–§6 gates, OMS/reconciliation integration, and explicit owner authorization specifying exact chains, contracts, and working-capital caps.

---

## 1. Vertical 1: Dutch-Auction Intent Solver Optimization (UniswapX / 1inch Fusion / CoW Protocol)

### 1.1 Exact Piecewise-Linear Dutch-Auction Decay Curve
Consider a user swap intent on base asset $B$ priced in quote USD ($Q = \text{size\_base} > 0$) active over UTC epoch timestamps $[t_{\text{start}}, t_{\text{end}}]$ with $t_{\text{end}} \ge t_{\text{start}}$ and optional expiry deadline $t_{\text{dead}} \ge t_{\text{end}}$ (default $t_{\text{dead}} = t_{\text{end}}$):

- **Normalized decay progress:**
  $$u(t) = \operatorname{clamp}\!\left(\frac{t - t_{\text{start}}}{t_{\text{end}} - t_{\text{start}}},\; 0,\; 1\right) \qquad \text{(for } t_{\text{end}} > t_{\text{start}}\text{)},$$
  and for an instant zero-duration RFQ ($t_{\text{end}} = t_{\text{start}}$), $u(t) = 0$ if $t < t_{\text{start}}$ else $1$.
- **Exact auction limit price at block timestamp $t$:**
  $$P(t) = P_{\text{start}} - (P_{\text{start}} - P_{\text{end}}) \cdot u(t).$$

This single algebraic equation governs both trade directions cleanly:
1. **User sells base (`side = "user_sell"`, $P_{\text{start}} \ge P_{\text{end}} > 0$):**
   - The user wants maximum quote per base at $t_{\text{start}}$ ($P_{\text{start}}$), decaying downward linearly to reserve floor $P_{\text{end}}$ at $t_{\text{end}}$.
   - The solver **buys** $Q$ base from the user at $P(t)$ and immediately hedges by **selling** $Q$ base into the CEX/Hyperliquid L2 **bid** stack.
2. **User buys base (`side = "user_buy"`, $0 < P_{\text{start}} \le P_{\text{end}}$):**
   - The user initially offers a low quote price $P_{\text{start}}$ at $t_{\text{start}}$, decaying upward (more quote offered per base, equivalently fewer base units demanded per dollar) to cap $P_{\text{end}}$ at $t_{\text{end}}$.
   - The solver **sells** $Q$ base to the user at $P(t)$ and immediately hedges by **buying** $Q$ base from the CEX/Hyperliquid L2 **ask** stack.

In both directions, solver gross spread strictly improves as $t$ advances from $t_{\text{start}}$ to $t_{\text{end}}$.

### 1.2 Finite-Depth L2 Hedge Book Walk (Never Mid)
Given an L2 order book snapshot $\mathcal{B} = (\{(p_i^{\text{bid}}, q_i^{\text{bid}})\}_{i=1}^{M_b}, \{(p_j^{\text{ask}}, q_j^{\text{ask}})\}_{j=1}^{M_a})$ sorted with bids descending and asks ascending (uncrossed: $p_1^{\text{bid}} < p_1^{\text{ask}}$):
- For a hedge **sell** (hedging `user_sell`), consume bid levels sequentially: $x_i = \min\!\big(q_i^{\text{bid}},\, \max(0, Q - \sum_{r<i} x_r)\big)$.
- For a hedge **buy** (hedging `user_buy`), consume ask levels sequentially identically.
- If total filled base $\sum x_i < Q$, the order is **not fully hedgeable** (`fully_hedged = False`, `should_fill = False`, `reject_reason = "INSUFFICIENT_HEDGE_DEPTH"`). Never fall back to mid-price extrapolation.
- Otherwise, exact executable hedge VWAP and notional are:
  $$P_{\text{hedge}} = \frac{\sum_i x_i p_i}{Q}, \qquad N_{\text{hedge}} = Q \cdot P_{\text{hedge}}.$$
- Mid-price $P_{\text{mid}} = \tfrac{1}{2}(p_1^{\text{bid}} + p_1^{\text{ask}})$ is computed **only** for diagnostic spread/impact reporting, never for fill valuation:
  $$\text{slip}_{\text{mid,bp}} = \begin{cases} \dfrac{P_{\text{mid}} - P_{\text{hedge}}}{P_{\text{mid}}} \times 10^4 & \text{(hedge sell)}, \\[6pt] \dfrac{P_{\text{hedge}} - P_{\text{mid}}}{P_{\text{mid}}} \times 10^4 & \text{(hedge buy)}. \end{cases}$$
- Book staleness gate (`GROUND_TRUTH.md` §6.1): if $\mathcal{B}$ carries a timestamp $t_{\text{book}}$ and $t_{\text{now}} - t_{\text{book}} > \Delta_{\text{stale}}$ (default `30.0 s`), the quote is rejected as `STALE_HEDGE_BOOK`.

### 1.3 All-In Net Edge & Cost Decomposition
At candidate fill timestamp $t \in [t_0, t_{\text{end}}]$ (where $t_0 = \max(t_{\text{start}}, t_{\text{now}})$):
1. **Gross spread USD:**
   $$\Pi_{\text{gross}}(t) = \begin{cases} Q \cdot \big(P_{\text{hedge}} - P(t)\big) & \text{if } \text{side} = \text{user\_sell}, \\ Q \cdot \big(P(t) - P_{\text{hedge}}\big) & \text{if } \text{side} = \text{user\_buy}. \end{cases}$$
2. **Hedge taker fee USD** (default $f_{\text{hedge}} = 4.5\text{ bp}$, Hyperliquid base perp taker per `GROUND_TRUTH.md` §1.1):
   $$C_{\text{fee}} = N_{\text{hedge}} \cdot \frac{f_{\text{hedge}}}{10{,}000}.$$
3. **Causal toxicity adverse-selection reserve USD** ($\delta_{\text{tox}} \in [0, 50]\text{ bp}$ from Vertical 3):
   $$C_{\text{tox}} = N_{\text{hedge}} \cdot \frac{\delta_{\text{tox}}}{10{,}000}.$$
4. **On-chain execution gas USD:** $C_{\text{gas}} = G \ge 0$ (default `$0.80`).
5. **Pre-tip surplus & builder tip USD** (fixed $B_{\text{fix}} \ge 0$ plus optional proportional share $\tau \in [0, 1)$):
   $$S_{\text{pre}}(t) = \Pi_{\text{gross}}(t) - C_{\text{fee}} - C_{\text{tox}} - C_{\text{gas}},$$
   $$C_{\text{tip}}(t) = B_{\text{fix}} + \tau \cdot \max\!\big(0,\; S_{\text{pre}}(t) - B_{\text{fix}}\big).$$
6. **Net Edge USD and Positive Excess Edge (bp):**
   $$\text{Net\_Edge}(t) = S_{\text{pre}}(t) - C_{\text{tip}}(t), \qquad e(t) = \max\!\left(0.0,\; \frac{\text{Net\_Edge}(t)}{N_{\text{hedge}}} \times 10{,}000\right).$$

### 1.4 Competing-Solver Hazard & Optimal Stopping Fill Time $t^*$
Compete against rival solvers modeled as an inhomogeneous Poisson arrival process whose instantaneous sniping hazard rate at time $s$ is proportional to visible positive excess edge:
$$h(s) = \lambda_{\text{comp}} \cdot e(s) \qquad [\text{units: }\text{s}^{-1}],$$
where $\lambda_{\text{comp}} \ge 0$ has units $\text{bp}^{-1}\,\text{s}^{-1}$ (default `0.08`).

Over any discrete block interval $[t_{j-1}, t_j]$ of duration $\Delta t_j = t_j - t_{j-1}$, the incremental survival probability against competing fills is:
$$p_{\text{surv},j} = \exp\!\left(-\lambda_{\text{comp}} \int_{t_{j-1}}^{t_j} e(s)\,ds\right) = \exp\!\big(-\lambda_{\text{comp}} \cdot \bar{e}_j \cdot \Delta t_j\big).$$
Because $e(s) = \max(0, a + b s)$ is piecewise linear on $[t_{j-1}, t_j]$ with at most one break-even root $t_{\text{be}}$, integrating exact $\int_{t_{j-1}}^{t_j} \max(0, a + bs)\,ds$ over each block interval eliminates quadrature error completely.

The cumulative win probability of waiting until discrete block $t_k$ (including optional submission latency $L \ge 0$ at $t_0$) is:
$$P_{\text{win}}(t_k) = \exp\!\left(-\lambda_{\text{comp}} \cdot e(t_0) \cdot L - \sum_{j=1}^{k} \lambda_{\text{comp}} \int_{t_{j-1}}^{t_j} e(s)\,ds\right).$$

The solver chooses the discrete block $t^* \in \{t_0, t_1, \dots, t_K\} \subseteq [t_0, t_{\text{end}}]$ maximizing Expected Net Profit:
$$t^* = \arg\max_{t_k \in \{t_0, \dots, t_K\}} \text{EV}(t_k), \qquad \text{EV}(t_k) = P_{\text{win}}(t_k) \cdot \text{Net\_Edge}(t_k).$$

**Closed-Form Continuous-Time Benchmark & Monotone Comparative Statics:**
Let $t_{\text{be}}$ be the exact break-even timestamp where $\text{Net\_Edge}(t_{\text{be}}) = 0$, and let $m = \frac{de}{dt} > 0$ (bp/sec) be the net edge accrual slope for $t > t_{\text{be}}$. On $\tau = t - t_{\text{be}} > 0$:
$$\Lambda(\tau) = \int_0^\tau \lambda_{\text{comp}} m s\, ds = \frac{1}{2}\lambda_{\text{comp}} m \tau^2, \qquad \text{EV}(\tau) \propto m\tau \exp\!\left(-\frac{1}{2}\lambda_{\text{comp}} m \tau^2\right).$$
Setting $\frac{d\,\text{EV}}{d\tau} = 0$ yields the unique interior optimum:
$$\tau^*_{\text{analytic}} = \frac{1}{\sqrt{\lambda_{\text{comp}} \cdot m}}, \qquad t^*_{\text{analytic}} = \operatorname{clamp}\!\left(t_{\text{be}} + \frac{1}{\sqrt{\lambda_{\text{comp}} \cdot m}},\; t_0,\; t_{\text{end}}\right),$$
with exact interior win probability $P_{\text{win}}(t^*_{\text{analytic}}) = e^{-1/2} \approx 0.60653$.

**Theorem (Competition Monotonicity):** Since $\frac{\partial^2}{\partial t\,\partial \lambda_{\text{comp}}} \ln \text{EV}(t; \lambda_{\text{comp}}) = -e(t) < 0$ on $\{t : e(t) > 0\}$, by Topkis's monotonicity theorem the optimal trigger time $t^*(\lambda_{\text{comp}})$ is **monotonically non-increasing** in $\lambda_{\text{comp}}$ (strictly decreasing on the interior): fiercer solver competition forces strictly earlier fills at smaller per-fill edge to preserve win probability. When $\lambda_{\text{comp}} = 0$, $P_{\text{win}} \equiv 1$ and $t^* = t_{\text{end}}$.

---

## 2. Vertical 2: Cross-Chain Bridge Fast-Fill Intent Solver (Across / Relay / CCTP)

### 2.1 Mechanics & Working-Capital Accounting
A user locks principal $N = \text{amount\_usd} > 0$ (USDC or ETH) in a verified escrow on a source chain and offers an instant relayer fee $f_{\text{rel}} = \text{relayer\_fee\_bp} / 10^4$ (typically `5–25 bp`) to any solver who immediately delivers funds on the destination chain (Arbitrum, Base, Optimism, HyperEVM). The solver's capital remains locked for `repay_hours` ($H > 0$) until canonical bridge / optimistic hub settlement repays the solver.

Using ACT/365 (`HOURS_PER_YEAR = 8760.0`):
1. **Gross relayer fee USD:**
   $$F_{\text{gross}} = N \cdot \frac{\text{relayer\_fee\_bp}}{10{,}000}.$$
2. **Destination fill gas USD:** $C_{\text{gas}} = \text{dest\_gas\_usd} \ge 0$.
3. **Canonical rebalance friction USD** (amortized cost of periodically bridging accumulated hub liquidity back to destination inventory):
   $$C_{\text{rebal}} = N \cdot \frac{\text{rebalance\_cost\_bp}}{10{,}000} + \text{rebalance\_fixed\_usd}.$$
4. **Finality / source-chain reorg risk haircut USD** (expected loss $p_{\text{reorg}} \cdot \text{LGD}$ from filling prior to hard L1 finality):
   $$C_{\text{reorg}} = N \cdot \frac{\text{reorg\_risk\_bp}}{10{,}000}.$$
5. **Operating profit before cost of capital:**
   $$\Pi_{\text{op}} = F_{\text{gross}} - C_{\text{gas}} - C_{\text{rebal}} - C_{\text{reorg}}.$$
6. **Working-capital financing cost USD** at opportunity cost $r_{\text{cap}} = \text{cost\_of\_capital\_apr} \ge 0$ (default `0.08`):
   $$C_{\text{cap}} = N \cdot r_{\text{cap}} \cdot \frac{H}{8760}.$$
7. **Exact Net Economic Profit USD:**
   $$\Pi_{\text{net}} = \Pi_{\text{op}} - C_{\text{cap}} = F_{\text{gross}} - C_{\text{cap}} - C_{\text{gas}} - C_{\text{rebal}} - C_{\text{reorg}}.$$
8. **Capital Deployed & Annualized Working-Capital ROE:**
   Let $K = N + C_{\text{gas}}$ be total upfront capital committed on destination chain:
   $$\text{ROE}_{\text{gross,ann}} = \frac{\Pi_{\text{op}}}{K} \cdot \frac{8760}{H}, \qquad \text{ROE}_{\text{net,ann}} = \frac{\Pi_{\text{net}}}{K} \cdot \frac{8760}{H} = \text{ROE}_{\text{gross,ann}} - r_{\text{cap}}\frac{N}{K}.$$
9. **Acceptance Gate & Break-Even Repay Horizon:**
   $$\text{accept} \iff \big(\Pi_{\text{net}} > \Pi_{\min}\big) \;\land\; \big(\text{ROE}_{\text{net,ann}} \ge \text{min\_ann\_roe}\big)$$
   (default $\Pi_{\min} = 0.0$, $\text{min\_ann\_roe} = 0.18$). Whenever $\Pi_{\text{op}} > 0$, the exact maximum repay duration clearing the ROE hurdle is:
   $$H_{\text{BE}} = \frac{8760 \cdot \Pi_{\text{op}}}{K \cdot \text{min\_ann\_roe} + N \cdot r_{\text{cap}}}.$$

**Monotonicity Invariants:**
- $\dfrac{\partial\,\text{ROE}_{\text{net,ann}}}{\partial r_{\text{cap}}} = -\dfrac{N}{K} < 0$: strictly shrinks with higher `cost_of_capital_apr`.
- $\dfrac{\partial\,\text{ROE}_{\text{net,ann}}}{\partial H} = -\dfrac{\Pi_{\text{op}}}{K}\cdot\dfrac{8760}{H^2} < 0$ for every positive-operating-margin intent ($\Pi_{\text{op}} > 0$), and $\dfrac{\partial \Pi_{\text{net}}}{\partial H} = -\dfrac{N r_{\text{cap}}}{8760} < 0$ unconditionally: strictly shrinks with longer `repay_hours`.

### 2.2 Baseline Bridge Protocol Profiles (Research Defaults)

| Profile Key | Protocol | Route | Typical Repay $H$ (h) | Dest Gas ($) | Rebalance (bp) | Reorg Haircut (bp) |
|---|---|---|---:|---:|---:|---:|
| `across_arb` | Across V3 | ETH $\to$ Arbitrum | 2.0 | $0.15 | 1.5 | 0.5 |
| `across_base` | Across V3 | ETH $\to$ Base | 2.0 | $0.06 | 1.5 | 0.5 |
| `across_op` | Across V3 | ETH $\to$ Optimism | 2.0 | $0.08 | 1.5 | 0.5 |
| `across_hyperevm` | Across / Fast Bridge | Arbitrum $\to$ HyperEVM | 1.5 | $0.08 | 2.0 | 0.8 |
| `relay_base` | Relay | Arbitrum $\to$ Base | 0.5 | $0.06 | 1.2 | 0.6 |
| `cctp_arb` | Circle CCTP | ETH $\to$ Arbitrum | 0.35 | $0.15 | 0.8 | 0.2 |

*(All values are offline research baselines; live relayer integration must query live gas, bundle repayment lags, and finality confirmations on-chain.)*

---

## 3. Vertical 3: Causal Toxic-vs-Retail RFQ Flow Scorer

### 3.1 Strictly Causal Filter & Markout Sign Convention
For an incoming RFQ at UTC timestamp $t = \text{current\_ts\_s}$ from originator $o$, only historical fills strictly satisfying causal availability may enter the score:
$$\mathcal{H}_{\text{causal}}(o, t) = \Big\{i \in \mathcal{H}(o) \;:\; t^{\text{fill}}_i \le t \;\land\; t^{\text{avail}}_i \le t\Big\},$$
where $t^{\text{avail}}_i = \max\!\big(t^{\text{mk}}_i,\, t^{\text{fill}}_i + H_{\text{mk}}\big)$ when an explicit markout arrival timestamp $t^{\text{mk}}_i$ or horizon $H_{\text{mk}} \ge 0$ is specified (in `simulate_solver_stream_causal`, $H_{\text{mk}} = 30.0\text{ s}$ so a 30s post-fill markout is **never** visible until 30 full seconds after the fill!). Any record violating causal availability is dropped and counted in `n_future_ignored`.

**Markout Sign Convention (`markout_30s_bp`):**
- Solver-perspective 30-second post-fill markout in basis points:
  - Positive (`> 0 bp`): price moved favorably or stayed flat after filling — **benign retail flow**.
  - Negative (`< 0 bp`): price moved adversely against the solver within 30s — **toxic informed arbitrageur flow**.
- Default hard-reject adverse threshold: `max_toxic_markout_bp = -8.0` (must be strictly `< 0`).

### 3.2 Three-Factor Causal Toxicity Score, Spread Pad & Reject Gate
1. **Recency-Weighted Empirical-Bayes Markout Component ($s_{\text{mk}} \in [0, 1]$):**
   With exponential decay half-life $\tau_{1/2} = 3600\text{ s}$ ($w_i = 2^{-(t - t^{\text{fill}}_i)/\tau_{1/2}}$) and neutral prior pseudo-count $n_0 = 1.0$ centered at $0.0\text{ bp}$:
   $$\bar{m}_{\text{raw}}(t) = \frac{\sum_{i \in \mathcal{H}_{\text{causal}}} w_i m_i}{\sum_i w_i}, \qquad \bar{m}_{\text{shrunk}}(t) = \frac{\sum_{i \in \mathcal{H}_{\text{causal}}} w_i m_i}{n_0 + \sum_i w_i}.$$
   $$s_{\text{mk}}(t) = \operatorname{clamp}\!\left(\frac{\max(0.0,\, -\bar{m}_{\text{shrunk}}(t))}{|\text{max\_toxic\_markout\_bp}|},\; 0.0,\; 1.0\right).$$
2. **Order-Size-to-Depth Ratio Component ($s_{\text{sz}} \in [0, 1]$):**
   Let $\rho_{\text{sz}}(t) = \text{order\_notional\_usd} / \text{book\_depth\_usd}$ (using current RFQ ratio when provided, else causal historical weighted mean):
   $$s_{\text{sz}}(t) = \operatorname{clamp}\!\left(\frac{\rho_{\text{sz}}(t)}{0.50},\; 0.0,\; 1.0\right).$$
3. **Volatility Burst State Component ($s_{\text{vol}} \in [0, 1]$):**
   Let $v_{\text{burst}}(t) = \sigma_{\text{short}}(t) / \sigma_{\text{baseline}}(t)$ (calm $= 1.0$, extreme shock $\ge 3.0$):
   $$s_{\text{vol}}(t) = \operatorname{clamp}\!\left(\frac{v_{\text{burst}}(t) - 1.0}{2.0},\; 0.0,\; 1.0\right).$$
4. **Composite Score, Hard Toxic Floor, Spread Pad & Rejection:**
   $$S_{\text{base}}(t) = \operatorname{clamp}\!\big(0.60\, s_{\text{mk}}(t) + 0.20\, s_{\text{sz}}(t) + 0.20\, s_{\text{vol}}(t),\; 0.0,\; 1.0\big).$$
   If $n_{\text{causal}} \ge 1$ and $\bar{m}_{\text{shrunk}}(t) \le \text{max\_toxic\_markout\_bp}$, the originator has breached the adverse-markout floor:
   $$S_{\text{tox}}(t) = \max\!\left(S_{\text{base}}(t),\; 0.85 + 0.15 \cdot \operatorname{clamp}\!\left(\frac{|\bar{m}_{\text{shrunk}}(t)| - |\text{max\_toxic\_markout\_bp}|}{|\text{max\_toxic\_markout\_bp}|},\; 0,\; 1\right)\right), \quad \text{reject} = \text{True}.$$
   Otherwise $S_{\text{tox}}(t) = S_{\text{base}}(t)$ and $\text{reject} = (S_{\text{tox}}(t) \ge \theta_{\text{reject}})$ with default $\theta_{\text{reject}} = 0.75$.

   **Recommended Spread Pad (`0..50 bp`):**
   $$\delta_{\text{pad}}(t) = \operatorname{clamp}\!\big(50.0 \cdot S_{\text{tox}}(t),\; 0.0,\; 50.0\big).$$

---

## 4. Causal Stream Replay & Risk Caps (`simulate_solver_stream_causal`)

The causal replay engine processes a time-ordered stream of mixed `"dutch_auction"`, `"bridge_fast_fill"`, and `"markout_observation"` events with strict invariants:
1. **Monotone UTC Timestamps:** Non-decreasing `ts_s`; out-of-order streams raise `ValueError`.
2. **Zero Future Markout Leakage:** Realized 30s post-fill markouts attached to an event at $t$ enter a pending queue stamped $t_{\text{avail}} = t + H_{\text{mk}}$ (`30.0 s`) and are flushed into causal originator history **only** when a later event arrives at $t' \ge t_{\text{avail}}$.
3. **Working-Capital & Inventory Caps:**
   - Every accepted bridge fast-fill locks `amount_usd + dest_gas_usd` until exact repayment time $t + 3600 \cdot \text{repay\_hours}$, enforcing global `max_working_capital_usd`, optional per-chain cap, and per-intent `max_single_intent_usd`.
   - Every accepted Dutch-auction fill locks settlement working capital (`hedge_notional_usd * hedge_margin_frac` plus active inventory exposure) until $t + \text{dutch\_settlement\_hold\_s}$, enforcing `max_inventory_usd` and `max_working_capital_usd`.
   - Matured locks release causally before evaluating each new event at timestamp $t$.

---

## 5. Honest Failure Modes & Operational Risks

1. **Non-Atomic Cross-Domain Leg Risk (On-Chain Fill vs CEX/Hyperliquid Perp Hedge):** On-chain Dutch-auction execution and CEX/Hyperliquid perp hedging occur in separate finality domains. If the on-chain tx reverts after hedging (or fills after the CEX book moves away during a volatility shock), the solver carries unhedged directional inventory. Mitigations: private builder bundles (`Flashbots`/`BuilderNet`), conservative `toxicity_pad_bp`, strict `max_inventory_usd`, and immediate IOC hedge verification.
2. **Sybil / Address Rotation by Informed Arbitrageurs:** Toxic flow originators can rotate fresh EVM addresses to reset per-originator markout history to cold-start (`n_causal_fills = 0`). Mitigations: cluster by router/relayer/aggregator tags, apply size-to-depth + volatility burst components even at cold start, and tighten cold-start caps during high `vol_burst_ratio`.
3. **Source-Chain Reorgs & Bridge Escrow Bugs:** Filling an unfinalized L1/L2 bridge deposit exposes the solver to 100% principal loss if a deep reorg invalidates the origin deposit or if a bridge oracle/UMA dispute stalls repayment far beyond `repay_hours`. Mitigations: dynamic confirmation wait scaled by notional, `reorg_risk_bp` haircut, and hard per-chain exposure limits.
4. **Liquidity Fragmentation & Inventory Imbalance:** One-way bridge demand drains destination USDC rapidly, forcing expensive emergency canonical rebalancing (widening `rebalance_cost_bp`) or idle capital stuck on the wrong chain.
5. **Solver Competition Regime Shifts:** Underestimating $\lambda_{\text{comp}}$ causes persistent fill misses (late bidding), while overestimating $\lambda_{\text{comp}}$ leaves unnecessary spread on the table. $\lambda_{\text{comp}}$ must be calibrated out-of-sample on historical auction fill-time tapes with purged walk-forward validation (`GROUND_TRUTH.md` §6.3).

---

## 6. Research Discipline & Offline Verification Criteria (`docs/GROUND_TRUTH.md` §5–§6)

- **Registration:** Pending review and merge into `docs/HL_EDGE.md` and `apex/trials.py` by the main agent before running any historical production/tape trial.
- **Mandatory Offline Invariants Verified in `tests/test_intent_rfq_solver.py`:**
  1. Exact piecewise-linear Dutch-auction decay curve at $t < t_{\text{start}}$, $t = t_{\text{start}}$, interior points, $t = t_{\text{end}}$, $t > t_{\text{end}}$ for both `user_sell` and `user_buy` sides.
  2. Optimal fill time $t^*$ shifts monotonically earlier as competing-solver hazard $\lambda_{\text{comp}}$ increases (and agrees with closed-form $t_{\text{be}} + 1/\sqrt{\lambda m}$ on fine grids).
  3. Strict finite-depth L2 book walking (never mid!): thin books worsen VWAP strictly relative to mid and top-of-book, and insufficient depth returns `should_fill = False` with zero hallucinated fills.
  4. Bridge fast-fill annualized working-capital ROE and net USD profit shrink monotonically with longer `repay_hours` and higher `cost_of_capital_apr`, honoring gas, canonical rebalance, and reorg risk haircuts plus the `min_ann_roe` gate.
  5. Causal RFQ toxicity classifier blocks toxic negative-markout originators (`reject=True`), widens moderately adverse/vol-burst flow (`0..50 bp`), quotes tight on benign retail flow, and ignores any future records with `fill_ts_s > current_ts_s`.
  6. **Mandatory Lookahead Shuffling Test (`GROUND_TRUTH.md` §0.2 / §6.5):** Scrambling all stream events strictly after cutoff $t_0$ produces bit-for-bit identical decisions, optimal fill times, toxicity scores, bridge ROE scores, working-capital utilization, and PnL for every event $\le t_0$ (while confirming events $> t_0$ differ).
  7. Inventory & working-capital caps enforced causally across overlapping bridge advances and Dutch-auction settlements, with capital releasing cleanly upon settlement maturity.
  8. Strict JSON safety (`json.dumps(..., allow_nan=False)`) and static AST audit confirming zero network, wallet, signing, private-key, or disk I/O imports/calls.
