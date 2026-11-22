# Deterministic Price-Time Priority (FIFO) CLOB Matching Engine & Multi-Agent Microstructure Simulator Specification

Status: Pending review (strictly offline simulation; zero network, zero disk I/O).
Governing rules: `docs/GROUND_TRUTH.md` (§0, §1, §3, §6) and `docs/pending/INTAFACED_ADAPTER_SPEC.md`.
Module: `apex/sim/matching_engine_sim.py`
Test suite: `tests/test_matching_engine_sim.py`

---

## 1. Purpose & Design Invariants

APEX requires an offline, bit-for-bit repeatable Central Limit Order Book (CLOB) matching engine and multi-agent microstructure simulator to stress-test quoting, inventory skew, toxicity pullback, and cancel/replace latency sensitivity for **Intafaced House MM** and **Smart Maker** engines prior to any live deployment.

### 1.1 Hard Invariants (`GROUND_TRUTH` §0.2, §6)

1. **Exact Fixed-Point Arithmetic (`Decimal`):** All prices, quantities, notional values, fees, positions, average entry prices, and realized/unrealized PnL are computed strictly in Python `decimal.Decimal` — never binary floats — eliminating floating-point drift and ensuring exact cent/tick/lot reconciliation.
2. **Strict Tick & Lot Validation:** Every price must be strictly positive, finite, and an exact integer multiple of `tick_size`; every quantity must be strictly positive, finite, and an exact integer multiple of `lot_size`. Off-tick or off-lot orders are rejected deterministically (`INVALID_TICK`, `INVALID_LOT`) without mutating book state.
3. **Price-Time Priority (Strict FIFO):**
   - Bids are ranked by `(-price, seq)` (highest price first, earliest monotonic `seq` first within a price level).
   - Asks are ranked by `(+price, seq)` (lowest price first, earliest monotonic `seq` first within a price level).
   - Every resting match executes strictly at the **resting maker's limit price** — never at mid price.
4. **No Crossed Book:** After every `submit_order`, `cancel_order`, `modify_order`, or `trigger_stops` transition, either one side is empty or $\text{best\_bid} < \text{best\_ask}$ strictly.
5. **Idempotent Client Order IDs:** Within an account (`owner_id`), a non-`None` `client_order_id` is unique for the lifetime of the engine. Re-submitting an existing `(owner_id, client_order_id)` is rejected (`DUPLICATE_CLIENT_ORDER_ID`) with zero state mutation.
6. **Zero-Sum Conservation (Pre-Fee):** Across all participating accounts $i \in \mathcal{A}$:
   $$\sum_{i \in \mathcal{A}} q_i = 0, \qquad \sum_{i \in \mathcal{A}} \left(\text{realized\_pnl}_i + \text{unrealized\_pnl}_i(P_{\text{mark}})\right) = 0.$$
   With fees, $\sum_i \text{net\_pnl}_i = -\sum_i \text{fees\_paid}_i$ identically.
7. **Clock-Domain Separation (`GROUND_TRUTH` §0.2):**
   - `send_ts_ms`: sender local dispatch timestamp.
   - `deliver_ts_ms`: deterministic arrival timestamp at the target (`send_ts_ms + latency_ms`).
   - `event_ts_ms` (`ts_ms`): authoritative matching-engine event timestamp stamped on acks, trades, and book snapshots.
   - `md_event_ts_ms` vs `now_ms`: strategy callbacks observe market data captured at `md_event_ts_ms` only when `now_ms = md_event_ts_ms + md_latency_ms`, preventing future lookahead.
8. **Pure Offline Determinism & JSON Safety:** Zero network I/O, zero filesystem I/O, zero wall-clock reads (`time.time()`), pure stdlib + `numpy` (`np.random.default_rng(seed)`). Identical `(seed, scenario, latency, callback)` inputs produce bit-for-bit identical trajectories, fills, PnL, and JSON-serializable snapshots (`allow_nan=False`).

---

## 2. Formal CLOB Matching Rules

### 2.1 Tick & Lot Divisibility

Given $x > 0$ and step $\Delta > 0$ as finite `Decimal` values with normalized exponents $e_x, e_\Delta$, let $e = \min(e_x, e_\Delta)$, $X = \text{int}(x \cdot 10^{-e})$, and $D = \text{int}(\Delta \cdot 10^{-e})$. Divisibility holds iff:
$$D > 0 \quad \text{and} \quad X \bmod D = 0.$$
This integer-scaled check avoids `Decimal` precision overflow for arbitrary magnitudes and non-power-of-10 ticks (e.g., `0.05`, `0.25`).

### 2.2 Order Types & Time-In-Force Semantics

| Order Type | Price Requirement | Book Crossing Behavior | Residual Behavior | Special Rejection / Trigger Rules |
|---|---|---|---|---|
| `LIMIT` (GTC) | Required, valid tick | Sweeps opposite book in FIFO order while price crosses ($p_{\text{ask}} \le p_{\text{buy}}$ or $p_{\text{bid}} \ge p_{\text{sell}}$) | Unfilled residual rests on own-side FIFO queue with new monotonic `seq` | Rejects on invalid tick/lot, duplicate `client_order_id`, `REDUCE_ONLY` violation, or `min_notional` |
| `POST_ONLY` (ALO) | Required, valid tick | **Never crosses.** Pre-check before matching: rejects if BUY with $p \ge \text{best\_ask}$ or SELL with $p \le \text{best\_bid}$ | Always rests intact on own-side FIFO queue if accepted | Rejects atomically with `POST_ONLY_WOULD_CROSS` leaving book, queues, and STP untouched |
| `IOC` | Required, valid tick | Sweeps opposite book in FIFO order up to limit `price` | Any unfilled residual is cancelled immediately; never rests | Status `FILLED` if full fill, else `CANCELLED` (`IOC_PARTIAL_CANCELLED` or `IOC_NO_LIQUIDITY`) |
| `FOK` | Required, valid tick | **Atomic dry-run pre-check before touching book.** Verifies full `qty` can fill at/better than `price` honoring `STP` | Never rests; either fills 100% or cancels 0% | If fillable liquidity $< \text{qty}$ (or STP prevents full fill), rejects atomically (`FOK_INSUFFICIENT_LIQUIDITY`) with **zero mutation** to book, resting orders, or accounts |
| `MARKET` | Optional protective cap (`None` = unbounded) | Sweeps opposite book in FIFO order until filled, protective cap reached, or book exhausted | Any unfilled residual is cancelled immediately; never rests | Status `FILLED` or `CANCELLED` (`MARKET_INSUFFICIENT_LIQUIDITY`) |
| `STOP_MARKET` | `trigger_price` required (valid tick); optional protective `price` cap | Does not rest in L2 book; stored in stop book (`TRIGGER_PENDING`) until `trigger_stops(ref_px)` fires | On trigger, executes immediately as `MARKET` (with optional cap) in strict FIFO `seq` order | BUY stop fires iff $P_{\text{ref}} \ge P_{\text{trigger}}$; SELL stop fires iff $P_{\text{ref}} \le P_{\text{trigger}}$ |

### 2.3 Order Modification (`modify_order`) Priority Rules

For an active resting L2 order with remaining size $q_{\text{old}}$ at price $p_{\text{old}}$:
1. **In-place size reduction** ($p_{\text{new}} = p_{\text{old}}$ and $0 < q_{\text{new}} \le q_{\text{old}}$): updates `remaining_qty` in place and **preserves FIFO queue priority (`seq` unchanged)**.
2. **Size increase or price change** ($p_{\text{new}} \ne p_{\text{old}}$ or $q_{\text{new}} > q_{\text{old}}$): **loses FIFO queue priority** — pre-validates tick/lot/`POST_ONLY`/`REDUCE_ONLY` before touching state, then atomically removes the old resting order and re-inserts/matches with a fresh `seq` at the back of the target price queue.

### 2.4 `REDUCE_ONLY` Enforcement

Let $q_u$ be the current signed position of `owner_id` $u$ ($q_u > 0$ long, $q_u < 0$ short, $q_u = 0$ flat).
1. **Direction Gate:** If `reduce_only=True` and either $q_u = 0$, $(q_u > 0 \land \text{BUY})$, or $(q_u < 0 \land \text{SELL})$, reject immediately with `REDUCE_ONLY_WOULD_INCREASE`.
2. **Size Cap (Never Flip):**
   - For `FOK`: if $\text{qty} > |q_u|$, reject atomically with `REDUCE_ONLY_EXCEEDS_POSITION` (cannot all-or-nothing fill without flipping).
   - For `LIMIT`, `POST_ONLY`, `IOC`, `MARKET`, and triggered `STOP_MARKET`: clamp executable/resting quantity to $\min(\text{qty}, |q_u|)$, honoring `GROUND_TRUTH` §0.1 ("reductions never blocked").
3. **Min-Notional Exemption (`GROUND_TRUTH` §1.1):** When `min_notional > 0`, a `reduce_only=True` order whose effective quantity closes the entire open position ($\text{qty}_{\text{eff}} = |q_u|$) is exempted from `MIN_NOTIONAL`.
4. **Dynamic Post-Fill Trim:** Whenever an account's position shrinks, flattens, or flips due to any fill, all resting `reduce_only` orders for that account are automatically trimmed (reducing excess size) or cancelled (if flat or wrong-side), guaranteeing a resting `reduce_only` order can never increase or flip exposure.

### 2.5 Self-Trade Prevention (STP)

When an incoming order $I$ (remaining qty $r_I$, owner $u$, STP mode $M$) encounters a crossing resting order $R$ (remaining qty $r_R$) with the **same owner $u$**:

| STP Mode | Action on Resting Order $R$ | Action on Incoming Order $I$ | Trade Fill / Fee Emitted? |
|---|---|---|---|
| `CANCEL_NEWEST` (default) | Untouched in FIFO queue (`seq` and $r_R$ preserved) | Matching stops immediately; remaining $r_I$ is cancelled (never rests); prior fills against other owners remain valid | **No** |
| `CANCEL_OLDEST` | Removed from L2 book and marked `CANCELLED` | Continues matching subsequent resting orders (and rests residual if `LIMIT`) | **No** |
| `DECREMENT_AND_CANCEL` | Decremented by $d = \min(r_I, r_R)$; cancelled & removed if $r_R - d = 0$, else stays at queue head with $r_R - d$ | Decremented by $d = \min(r_I, r_R)$; matching stops if $r_I - d = 0$, else continues matching subsequent orders | **No** |
| `NONE` | Normal matching allowed (explicit opt-out only) | Normal matching allowed | Yes |

For `FOK` atomic pre-checks:
- Under `CANCEL_NEWEST` or `DECREMENT_AND_CANCEL`, encountering a same-owner crossing resting order before reaching full `qty` prevents complete fill $\implies$ atomic rejection (`FOK_INSUFFICIENT_LIQUIDITY`) with zero mutation.
- Under `CANCEL_OLDEST`, same-owner resting orders are excluded from available fillable liquidity during the dry-run scan; if external liquidity suffices for full `qty`, execution cancels those self-orders and fills completely; if external liquidity is insufficient, atomic rejection leaves those self-orders untouched.

### 2.6 Exact Account Position, Fee & PnL Accounting

For a fill of unsigned quantity $\Delta q > 0$ at execution price $p$ with fee rate $f$ (`maker_fee_rate` for resting maker, `taker_fee_rate` for incoming taker; signed so negative $f$ models a maker rebate):
- Signed quantity delta: $d = +\Delta q$ (BUY) or $d = -\Delta q$ (SELL).
- Notional: $N = \Delta q \cdot p$; Fee: $F = N \cdot f$.
- Position update from $(q, e)$:
  - **Opening / adding** ($q = 0$ or $\text{sgn}(q) = \text{sgn}(d)$):
    $$q' = q + d, \qquad e' = \frac{|q| e + |d| p}{|q'|}, \qquad \Delta\text{PnL}_{\text{real}} = 0.$$
  - **Reducing / closing / flipping** ($q \ne 0$ and $\text{sgn}(q) \ne \text{sgn}(d)$):
    $$c = \min(|d|, |q|), \qquad \Delta\text{PnL}_{\text{real}} = c \cdot (p - e) \cdot \text{sgn}(q), \qquad q' = q + d,$$
    $$e' = \begin{cases} 0 & q' = 0, \\ e & \text{sgn}(q') = \text{sgn}(q), \\ p & \text{sgn}(q') \ne \text{sgn}(q). \end{cases}$$
- Mark-to-market unrealized PnL at reference mark $P_{\text{mark}}$:
  $$\text{PnL}_{\text{unreal}} = q' \cdot (P_{\text{mark}} - e').$$
- Net PnL:
  $$\text{PnL}_{\text{net}} = \text{PnL}_{\text{real}} + \text{PnL}_{\text{unreal}} - \text{fees\_paid}.$$

---

## 3. Deterministic Discrete-Event Latency Queue (`LatencyEventQueue`)

Real market making fails primarily through **asynchronous latency races**, not static spread math. `LatencyEventQueue` maintains a min-heap ordered strictly by:
$$(\text{deliver\_ts\_ms},\; \text{seq},\; \text{event})$$
with three independently configurable deterministic wire latencies (integer milliseconds $\ge 0$):
- `order_latency_ms`: delay from strategy dispatch (`SUBMIT_ORDER`, `MODIFY_ORDER`) to matching-engine execution.
- `cancel_latency_ms`: delay from strategy dispatch (`CANCEL_ORDER`) to matching-engine execution.
- `md_latency_ms`: delay from exchange book snapshot emission (`MARKET_DATA`) to strategy callback delivery.

### 3.1 Modeling the Cancel-Race Adverse Pick-Off

Consider a shock at exchange time $t_0$:
1. Exchange state updates (fair price jumps, market data snapshot is emitted at $t_0$).
2. Strategy receives the delayed snapshot at $t_{\text{rx}} = t_0 + L_{\text{md}}$ and immediately dispatches `CANCEL_ORDER` for its stale resting quote $O$.
3. The cancel arrives at the matching engine at:
   $$t_{\text{cancel}} = t_0 + L_{\text{md}} + L_{\text{cancel}}.$$
4. Meanwhile, an informed taker sweep arrives at the matching engine at $t_{\text{sweep}} = t_0 + \delta_{\text{taker}}$.
5. **Race Outcome:**
   - If $t_{\text{cancel}} < t_{\text{sweep}}$ (or equal timestamp with lower `seq`): the cancel **wins** — $O$ is removed cleanly with zero adverse fill.
   - If $t_{\text{sweep}} < t_{\text{cancel}}$: the informed sweep **wins** — $O$ is filled at its stale price while latent fair value has already moved adversely; at $t_{\text{cancel}}$, the cancel arrives and receives `REJECTED (ORDER_NOT_FOUND)` (`late_cancels += 1`), and the fill is attributed as a **`cancel_race_adverse_fill`**.

Adverse selection markout on a strategy fill at price $p_{\text{fill}}$ against contemporaneous fair price $P_{\text{fair}}$:
$$\text{edge\_bps} = \begin{cases} \frac{P_{\text{fair}} - p_{\text{fill}}}{P_{\text{fair}}} \cdot 10^4 & \text{if BUY}, \\ \frac{p_{\text{fill}} - P_{\text{fair}}}{P_{\text{fair}}} \cdot 10^4 & \text{if SELL}. \end{cases}$$
A fill is adversely selected iff $\text{edge\_bps} < 0$.

---

## 4. Seeded Synthetic Market Microstructure Scenarios

`generate_synthetic_market_scenario(scenario_name, n_steps=500, seed=42, initial_mid=100.0)` uses a single isolated `numpy.random.default_rng(seed)` stream to generate $N$ discrete steps of length `step_ms = 100` ms. Every price is quantized onto `tick_size` and every order quantity onto `lot_size`.

| Scenario | Fair-Price & Arrival Dynamics | Liquidity & Spread Regime | Microstructure Stress Target |
|---|---|---|---|
| `CALM_TWO_SIDED` | Ornstein-Uhlenbeck mean reversion ($\sigma \approx 4\text{ bps/step}$, $\theta_{\text{mr}} = 0.02$) with balanced 50/50 noise taker flow | Stable full depth (`liquidity_multiplier ≈ 1.0`), tight `1–2` tick background half-spread, low toxicity (`0.05–0.25`) | Baseline spread capture, FIFO queue capture, inventory mean reversion |
| `HAWKES_TOXIC_BURST` | Self-exciting Hawkes intensity $\lambda_t = \mu + (\lambda_{t-1}-\mu)e^{-\beta} + \alpha N_{t-1}$ ($\mu=0.15, \alpha=0.65, \beta=0.85$) driving clustered directional informed sweeps (`15–45 bps` burst jumps, `offset_ms ∈ [15, 65]`) | Background half-spread widens (`2–5` ticks) during bursts; toxicity spikes to `0.65–0.98` | Cancel-race latency sensitivity, toxicity pullback, adverse selection measurement |
| `FLASH_CRASH_VACUUM` | 3 phases: calm (`0–25%`), sharp one-sided sell-off (`25–55%`, `-8%` to `-15%` drawdown), volatile partial recovery (`55–100%`) | Background MM depth collapses to `0.05–0.15x` and spreads blow out to `15–40` ticks during vacuum | Thin-book sweeps, inventory cap / drawdown containment, `STOP_MARKET` & `POST_ONLY` safety |
| `LIQUIDATION_CASCADE_REBOUND` | 4 phases: steady drift (`0–25%`), clustered forced `MARKET` liquidation waves (`25–50%`, `-10%` to `-16%`), V-shaped rebound (`50–80%`), normalization (`80–100%`) | Liquidity drops to `0.15–0.30x` during cascade (`toxicity ∈ [0.80, 1.0]`), then rebuilds during rebound | Liquidation overshoot, forced-flow toxicity vs post-cascade mean-reversion capture |

---

## 5. Replay Benchmark Contract (`run_clob_replay_benchmark`)

`run_clob_replay_benchmark(strategy_callback, scenario_name, latency_ms=25, seed=42, ...)` runs any user quoting/execution callback through the full latency-delayed `DeterministicCLOB` and `LatencyEventQueue`:

1. **Inputs:** Any callable `strategy_callback(obs) -> Sequence[OrderSpec | dict]` receiving strictly causal delayed snapshots (`bbo`, `l2`, `account`, `open_orders`, `recent_fills`, `recent_trades`, `toxicity`, `regime`, `mark_price`, `now_ms`, `md_event_ts_ms`).
2. **Outputs (100% JSON-safe dict, `allow_nan=False`):**
   - `pnl`: realized, unrealized, fees paid, net PnL (both float summary and exact `Decimal` strings), final & max absolute position.
   - `fills`: total, maker, and taker fill counts, maker/taker ratios, exact volumes, average markout in bps.
   - `latency_race`: `cancels_sent`, `cancels_succeeded`, `late_cancels`, `cancel_race_fills`, `cancel_race_adverse_fills`, `adverse_fills`, `adverse_fill_ratio`, `adverse_pnl_impact`.
   - `orders`: submitted, accepted, rejected counts, rejection reason histogram, STP event count.
   - `l2_spread_stats`: samples, mean/median/p95/min/max spread bps, mean top-5 bid/ask depth, one-sided book sample count.
   - `final_bbo`, `final_l2`, `final_account`, `market_summary`.

---

## 6. Verification Acceptance Criteria (`tests/test_matching_engine_sim.py`)

1. Strict FIFO queue priority at identical price ticks (partial fills drain earliest `seq` first; downsize modify preserves priority, upsize/reprice loses priority).
2. `POST_ONLY (ALO)` strict rejection on crossing/locking opposite touch with zero book/STP mutation.
3. `IOC` partial fill up to limit price plus immediate residual cancellation (never rests).
4. `FOK` atomic all-or-nothing rejection (including under STP conflicts) leaving book, queues, accounts, and sequences completely untouched.
5. `STOP_MARKET` buy/sell trigger rules (including FIFO trigger ordering and `REDUCE_ONLY` enforcement).
6. `REDUCE_ONLY` enforcement (reject flat/same-side, clamp/never-flip, dynamic post-fill trim, full-close min-notional exemption).
7. All three `STP` modes (`CANCEL_NEWEST`, `CANCEL_OLDEST`, `DECREMENT_AND_CANCEL`) preventing self-trades with exact queue/cancel/decrement behavior.
8. Strict `Decimal` tick/lot validation and duplicate `client_order_id` idempotency rejection.
9. Zero-sum position and pre-fee PnL conservation across multi-agent fills.
10. Deterministic latency race proof: holding seed and scenario fixed (`HAWKES_TOXIC_BURST`), increasing `cancel_latency_ms` strictly increases `cancel_race_adverse_fills` and `late_cancels`!
11. Exact bit-for-bit determinism across repeated runs with identical seed for all 4 scenarios and benchmark outputs.
12. Strict JSON serialization (`json.dumps(..., allow_nan=False)`) across all snapshots, acks, fills, scenario outputs, and benchmark reports.
