# HyperEVM <-> HyperCore Cross-Domain Arbitrage Simulator Specification

**Status:** Pending pre-registration specification (written before any real-tape run; awaiting main-agent review/merge into `docs/HL_EDGE.md` and trial-count increment per `docs/GROUND_TRUTH.md` §5).
- **Owned Module:** `apex/strategies/hyperevm_arb.py`
- **Verification Suite:** `tests/test_hyperevm_arb.py`
- **Safety Boundary:** Pure causal offline simulation (`stdlib` + `numpy` only). Contains zero wallets, zero private keys, zero `web3` / `eth_account` / signing imports, zero network calls, and zero order-submission paths. Passing any research gate authorizes at most a shadow/paper registration — never live capital or mainnet execution.

---

## 1. Domain Architecture & Execution Physics

Hyperliquid runs two execution domains under a single **HyperBFT** consensus layer:

1. **HyperCore (L1 CLOB):** Native central limit order book for spot, native perpetuals, and HIP-3 builder-deployed perpetuals (`xyz:`, `io:`, `para:`).
2. **HyperEVM (Smart-Contract Layer):** EVM execution environment hosting AMM DEX liquidity pools (constant-product $x \cdot y = k$ and concentrated-liquidity active-tick pools) with optional atomic EVM-internal flash accounting (`flash_fee_bp = 0.0` for singleton transient accounting, or `flash_fee_bp > 0` for paid flash loans).

### 1.1 Shared Consensus vs. Asynchronous Cross-Domain Settlement

Although HyperEVM and HyperCore share HyperBFT finality, **cross-domain arbitrage is NOT atomic**:

- **Reads (EVM -> Core):** HyperEVM read precompiles expose HyperCore state at EVM block boundaries, which can already lag intra-block HyperCore orderbook updates.
- **Writes (EVM -> Core via `CoreWriter`):** Order actions emitted from HyperEVM through the `CoreWriter` system contract are queued asynchronously onto HyperCore with a deliberate settlement lag `delay_ms` (multi-second order-action delay plus block inclusion time) designed to prevent toxic latency arbitrage against HyperCore makers.
- **Non-Atomic Leg Risk:** The HyperEVM swap finalizes atomically inside the EVM block, while the offsetting HyperCore hedge executes `delay_ms` later on a book that may have drifted, thinned, or rejected the IOC order (`iocCancelRejected`, `marketOrderNoLiquidityRejected`, `oracleRejected`, `perpMaxPositionRejected`). Atomic EVM flash accounting (`0 bp`) covers only intra-EVM balance transitions and **cannot** eliminate cross-domain settlement lag or partial-fill unwind risk.

### 1.2 Clock Domains & Quote Freshness (`GROUND_TRUTH.md` §0.2, §6.1)

Every stream observation strictly separates three clock domains:

- `evm_quote_ms`: HyperEVM block/state timestamp (epoch UTC ms).
- `core_quote_ms`: HyperCore L2 orderbook event timestamp (epoch UTC ms).
- `timestamp_ms`: Causal arrival/decision timestamp at the simulator (epoch UTC ms).

Causal invariants enforced at every step:
1. Stream events must be chronologically non-decreasing (`timestamp_ms >= last_timestamp_ms`); regressed events are rejected with `out_of_order` and never sorted retroactively.
2. Per-coin quote timestamps must be non-decreasing (`evm_quote_ms >= last_evm_quote_ms[coin]`, `core_quote_ms >= last_core_quote_ms[coin]`), else rejected with `out_of_order`.
3. Future-dated quotes (`evm_quote_ms > timestamp_ms` or `core_quote_ms > timestamp_ms`) violate causality and are rejected with `("future_quote", "stale_quote")`.
4. Effective quote age is $\text{age\_ms} = \max(\text{timestamp\_ms} - \text{evm\_quote\_ms},\ \text{timestamp\_ms} - \text{core\_quote\_ms})$. If $\text{age\_ms} > \text{max\_quote\_age\_ms}$ (default `5_000 ms`), the quote is rejected with `stale_quote`.

---

## 2. Ground-Truth Venue Rules & Fee Tiers (`docs/GROUND_TRUTH.md` §1.1)

All HyperCore execution constants are anchored directly to `docs/GROUND_TRUTH.md` §1.1 (base tier; staking/volume discounts are not assumed):

| Market / Tier | Taker (bp) | Maker (bp) | Constant Name | Ground-Truth Notes |
|---|---:|---:|---|---|
| HyperCore Native Perp | `4.5` | `1.5` | `HL_PERP_TAKER_BP`, `HL_PERP_MAKER_BP` | Base tier (`hl_maker.py:20`, `desk/execution.py:45`) |
| HyperCore Native Spot | `7.0` | `4.0` | `HL_SPOT_TAKER_BP`, `HL_SPOT_MAKER_BP` | Base tier (`hl_maker.py:21`, `hl_edge.py:29`) |
| HIP-3 Builder Growth Mode (`xyz:`, `io:`) | `0.9` | `0.3` | `HIP3_GROWTH_TAKER_BP`, `HIP3_GROWTH_MAKER_BP` | Deployer-controlled; 30-day cooldown (`hl_xyz.py:34`) |
| HIP-3 Builder Standard Mode (`para:`, expired) | `9.0` | `3.0` | `HIP3_STANDARD_TAKER_BP`, `HIP3_STANDARD_MAKER_BP` | Executioner conservative rate (`desk/execution.py:51`) |

Additional hard venue rules:
- **Minimum order notional:** `MIN_ORDER_USD = 10.0` USD (`mainnet.py:64`, `stack_testnet.py:63`). Both requested `size_usd` and realized Core leg notional must satisfy $\ge \$10.0$, else rejected with `below_min_order`.
- **Order execution:** Cross-domain hedges cross the spread as IOC taker orders (no mid fills ever). Hyperliquid IOC market-order wrappers cap slippage at `HL_IOC_MAX_SLIPPAGE_BP = 50.0 bp` (`0.5%`) and decision-mid price band at `HL_PRICE_BAND_BP = 100.0 bp` (`1.0%`).
- **Tick size rule:** 5 significant figures, $\text{tick}(p) = 10^{\lfloor \log_{10} p \rfloor - 4}$ (`flow_mm.py:65`).
- **Front-end builder fee code:** `0.0 bp` (APEX disables ccxt builder fees).
- **Annualisation clock:** 24/7 crypto year $T_{\text{yr}} = 365 \times 86{,}400 = 31{,}536{,}000\text{ s}$ (`GROUND_TRUTH.md` §1.2, §5).

---

## 3. Mathematical Specification

### 3.1 Canonical Directions & Units

Prices $P$ are in quote USD (USDC) per 1 unit of base asset (`coin`). Notional sizes $S$ and PnL terms are in USD. Basis points are defined strictly as $\text{bp} = 10^4 \times (\text{USD} / S)$.

Two canonical directions (`side`):
- `buy_evm_sell_core` (alias `buy_evm`): Spend $S = \text{size\_usd}$ quote USD to buy $\Delta x$ base on HyperEVM; sell exact $\Delta x$ base into HyperCore L2 **bids**.
- `sell_evm_buy_core` (alias `sell_evm`): Buy $q = S / P_{\text{core}}^{\text{top}}$ base from HyperCore L2 **asks**; sell exact $q$ base into HyperEVM for quote USD $\Delta y_{\text{out}}$.

Both directions enforce exact base-unit delta neutrality ($\Delta x_{\text{evm}} = \Delta x_{\text{core}}$) on full fills.

### 3.2 HyperEVM AMM Leg

Let $f_{\text{evm}} = \text{evm\_fee\_bp} \times 10^{-4} \in [0, 1)$.

#### Constant-Product Pool (`pool_type = "constant_product"`)
Reserves $(R_x, R_y)$ with $R_x > 0$ (base), $R_y > 0$ (quote USD), invariant $R_x R_y = k$, marginal spot price $P_{\text{evm}}^0 = R_y / R_x$.

- **Buy base with $S$ quote USD:**
  $$\Delta y_{\text{net}} = S(1 - f_{\text{evm}}), \qquad \Delta x = \frac{R_x \Delta y_{\text{net}}}{R_y + \Delta y_{\text{net}}}, \qquad P_{\text{evm}}^{\text{eff}} = \frac{S}{\Delta x}$$
  Exact fee + impact decomposition (algebraic identity):
  $$\text{EvmFee\_USD} = S \cdot f_{\text{evm}}, \qquad \text{EvmImpact\_USD} = \Delta y_{\text{net}} - \Delta x \cdot P_{\text{evm}}^0 = \frac{\Delta y_{\text{net}}^2}{R_y + \Delta y_{\text{net}}} \ge 0$$
  $$\text{EvmFee\_USD} + \text{EvmImpact\_USD} = S - \Delta x \cdot P_{\text{evm}}^0$$

- **Sell $q$ base into pool:**
  $$\Delta x_{\text{net}} = q(1 - f_{\text{evm}}), \qquad \Delta y_{\text{out}} = \frac{R_y \Delta x_{\text{net}}}{R_x + \Delta x_{\text{net}}}, \qquad P_{\text{evm}}^{\text{eff}} = \frac{\Delta y_{\text{out}}}{q}$$
  Exact fee + impact decomposition:
  $$\text{EvmFee\_USD} = f_{\text{evm}} \cdot q \cdot P_{\text{evm}}^0, \qquad \text{EvmImpact\_USD} = \Delta x_{\text{net}} P_{\text{evm}}^0 - \Delta y_{\text{out}} = \frac{R_y \Delta x_{\text{net}}^2}{R_x(R_x + \Delta x_{\text{net}})} \ge 0$$
  $$\text{EvmFee\_USD} + \text{EvmImpact\_USD} = q \cdot P_{\text{evm}}^0 - \Delta y_{\text{out}}$$

#### Concentrated-Liquidity Pool (`pool_type = "concentrated_liquidity"`)
Active tick liquidity $L > 0$, spot price $P_0 \in (P_a, P_b)$ with range $[P_a, P_b]$, virtual reserves $x_{\text{virt}} = L / \sqrt{P_0}$ and $y_{\text{virt}} = L \sqrt{P_0}$, real reserves $x_{\text{real}} = L(1/\sqrt{P_0} - 1/\sqrt{P_b})$ and $y_{\text{real}} = L(\sqrt{P_0} - \sqrt{P_a})$.

- **Buy base capacity before crossing $P_b$:** $\Delta y_{\max} = L(\sqrt{P_b} - \sqrt{P_0})$.
  If $\Delta y_{\text{net}} > \Delta y_{\max}$, active liquidity is exhausted and the trade is rejected with `thin_evm_pool`. Otherwise, swap output and fee/impact decomposition follow the exact same formulas using $(x_{\text{virt}}, y_{\text{virt}})$.
- **Sell base capacity before crossing $P_a$:** $\Delta x_{\max} = L(1/\sqrt{P_a} - 1/\sqrt{P_0})$.
  If $\Delta x_{\text{net}} > \Delta x_{\max}$, active liquidity is exhausted and rejected with `thin_evm_pool`. Otherwise, swap output and decomposition use $(x_{\text{virt}}, y_{\text{virt}})$.

### 3.3 HyperCore L2 Orderbook Walk (Never Mid Fills)

Given ordered depth levels $\{(p_k, s_k)\}_{k=1}^m$ (bids sorted descending for `buy_evm_sell_core`; asks sorted ascending for `sell_evm_buy_core`) and target base quantity $q > 0$, `walk_core_book(levels, q)` sequentially consumes:
$$t_k = \min\!\left(s_k,\ \max\!\left(0,\ q - \sum_{j < k} t_j\right)\right)$$
yielding:
$$q_{\text{fill}} = \sum_{k=1}^m t_k, \qquad q_{\text{unfill}} = q - q_{\text{fill}}, \qquad N_{\text{core}} = \sum_{k=1}^m t_k p_k$$
$$P_{\text{core}}^{\text{vwap}} = \frac{N_{\text{core}}}{q_{\text{fill}}}, \qquad P_{\text{core}}^{\text{worst}} = p_{k_{\max}}$$
If $q_{\text{unfill}} > 0$ (or book empty), the trade is rejected with `thin_core_book`.

On full fill ($q_{\text{fill}} = q$):
- Core L2 walk impact beyond top-of-book $P_{\text{core}}^{\text{top}} = p_1$:
  $$\text{CoreImpact\_USD} = \begin{cases} q(P_{\text{core}}^{\text{top}} - P_{\text{core}}^{\text{vwap}}) \ge 0 & \text{(buy\_evm\_sell\_core)} \\ q(P_{\text{core}}^{\text{vwap}} - P_{\text{core}}^{\text{top}}) \ge 0 & \text{(sell\_evm\_buy\_core)} \end{cases}$$
- Core taker fee:
  $$\text{CoreFee\_USD} = N_{\text{core}} \cdot (\text{core\_fee\_bp} \times 10^{-4})$$

### 3.4 Cross-Domain Latency Adverse-Selection Drag

During the asynchronous `CoreWriter` settlement delay $\tau = \text{delay\_ms} / 1000\text{ s}$, the unhedged Core leg is exposed to adverse mid-price drift proportional to realized volatility $\sigma_{\text{ann}}$ and an adverse-selection intensity factor $z_{\text{adverse}} \ge 0$:
$$\sigma_s = \frac{\sigma_{\text{ann}}}{\sqrt{T_{\text{yr}}}}, \qquad d_{\text{lat}} = \sigma_s \cdot \sqrt{\tau} \cdot z_{\text{adverse}} = \sigma_{\text{ann}} \cdot \sqrt{\frac{\tau}{31{,}536{,}000}} \cdot z_{\text{adverse}}$$
$$\text{LatencyDrag\_USD} = N_{\text{core}} \cdot d_{\text{lat}}$$

Illustrative latency drag $d_{\text{lat}}$ (in bps) at $z_{\text{adverse}} = 1.0$:

| `delay_ms` | $\sigma_{\text{ann}} = 0.40$ | $\sigma_{\text{ann}} = 0.80$ | $\sigma_{\text{ann}} = 1.50$ |
|---:|---:|---:|---:|
| `500 ms` | `0.50 bp` | `1.01 bp` | `1.89 bp` |
| `2,000 ms` | `1.01 bp` | `2.01 bp` | `3.78 bp` |
| `5,000 ms` | `1.59 bp` | `3.19 bp` | `5.97 bp` |

Monotonicity invariant: for $N_{\text{core}} > 0$ and $z_{\text{adverse}} > 0$, $\partial\,\text{Net\_USD}/\partial\,\text{delay\_ms} < 0$ and $\partial\,\text{Net\_USD}/\partial\,\sigma_{\text{ann}} < 0$.

### 3.5 Non-Atomic Leg-Risk & Partial-Fill Unwind Cost

Because the EVM swap is irreversible once included on-chain, any unhedged base residual $q_{\text{unfill}} > 0$ (or a dropped/rejected `CoreWriter` order occurring with probability $p_{\text{fail}} = \text{leg\_fail\_prob} \in [0, 1]$) must be unwound back against the post-trade HyperEVM pool:

- **Post-trade unwind cost** $C_{\text{unwind}}(q_u)$: cost of reversing $q_u$ back through the post-trade EVM pool (incurring a second EVM swap fee + curvature impact) plus an extra unwind gas fee `gas_usd` and adverse drift $q_u P_{\text{evm}}^0 d_{\text{lat}}$.
- On a full Core fill ($q_{\text{unfill}} = 0$): `unwind_cost_usd` reports $C_{\text{unwind}}(q)$ as a diagnostic risk measure, and `leg_risk_usd` $= p_{\text{fail}} \cdot C_{\text{unwind}}(q)$ is deducted from expected net profit.
- On a partial Core fill ($q_{\text{unfill}} > 0$): trade is rejected (`thin_core_book`), and `net_usd` prices the partial Core fill plus mandatory unwind $C_{\text{unwind}}(q_{\text{unfill}})$ of the unhedged residual.

### 3.6 Exact Additive Net Expected Profit Identity

Define top-of-book gross edge on full fill ($q_{\text{fill}} = q$):
$$\text{GrossEdge\_USD} = \begin{cases} q(P_{\text{core}}^{\text{top}} - P_{\text{evm}}^0) & \text{(buy\_evm\_sell\_core)} \\ q(P_{\text{evm}}^0 - P_{\text{core}}^{\text{top}}) & \text{(sell\_evm\_buy\_core)} \end{cases}$$
Optional flash accounting fee: $\text{FlashFee\_USD} = S \cdot (\text{flash\_fee\_bp} \times 10^{-4})$.

Exact additive decomposition:
$$\text{Net\_USD} = \text{GrossEdge\_USD} - \text{EvmImpact\_USD} - \text{EvmFee\_USD} - \text{CoreImpact\_USD} - \text{CoreFee\_USD} - \text{FlashFee\_USD} - \text{Gas\_USD} - \text{LatencyDrag\_USD} - \text{LegRisk\_USD}$$
which algebraically collapses to realized cross-domain cash flow minus explicit frictions:
- `buy_evm_sell_core`: $(q P_{\text{core}}^{\text{vwap}} - S) - \text{CoreFee} - \text{FlashFee} - \text{Gas} - \text{LatencyDrag} - \text{LegRisk}$
- `sell_evm_buy_core`: $(\Delta y_{\text{out}} - q P_{\text{core}}^{\text{vwap}}) - \text{CoreFee} - \text{FlashFee} - \text{Gas} - \text{LatencyDrag} - \text{LegRisk}$

### 3.7 Explicit Rejection Codes

A candidate trade has `accepted = True` if and only if `rejection_reasons` is empty:
- `stale_quote`: quote age exceeds `max_quote_age_ms` or quote timestamp is negative/future-dated.
- `future_quote`: quote timestamp strictly exceeds decision `timestamp_ms` (paired with `stale_quote`).
- `out_of_order`: stream event or per-coin quote timestamp moved backwards.
- `below_min_order`: `size_usd < min_order_usd` or realized Core leg notional `< min_order_usd` ($10 default).
- `thin_core_book`: Core L2 book empty or `unfilled_qty > 0`.
- `thin_evm_pool`: swap exceeds concentrated-liquidity active-tick boundary or pool capacity.
- `core_slippage_cap`: worst walked Core level slips more than optional `max_core_slippage_bp` from top-of-book.
- `cooldown_active`: coin still inside configured post-trade cooldown window.
- `negative_net_edge`: `net_usd <= 0.0` (or non-finite).

### 3.8 Deterministic Optimal Sizing (`optimal_cross_domain_size`)

We seek:
$$S^* = \arg\max_{S \in [S_{\min},\ S_{\text{cap}}]} \text{Net\_USD}(S)$$
subject to strict feasibility caps:
$$S_{\text{cap}} = \min\!\left(S_{\max}^{\text{notional}},\ S_{\max}^{\text{pool}},\ S_{\max}^{\text{core\_depth}}\right)$$
where:
- $S_{\min} = \text{min\_order\_usd}$ (`$10.0`),
- $S_{\max}^{\text{pool}}$ enforces `max_pool_fraction` of pool quote capacity (and active-tick bounds for concentrated liquidity),
- $S_{\max}^{\text{core\_depth}}$ is the exact notional corresponding to total available Core L2 base depth $\sum_k s_k$.

**Closed-form benchmark (deep flat Core bid $P_c$, constant-product `buy_evm_sell_core`, $p_{\text{fail}} = 0$):**
With $P_{\text{eff}} = P_c(1 - f_{\text{core}} - d_{\text{lat}})$, maximizing $\Pi(S) = P_{\text{eff}} \frac{R_x S(1 - f_{\text{evm}})}{R_y + S(1 - f_{\text{evm}})} - S(1 + f_{\text{flash}}) - G$ gives the unique global maximizer:
$$S^*_{\text{analytic}} = \frac{\sqrt{\frac{P_{\text{eff}} R_x R_y (1 - f_{\text{evm}})}{1 + f_{\text{flash}}}} - R_y}{1 - f_{\text{evm}}}$$

**General multi-level L2 algorithm:** Because L2 depth creates piecewise-linear kinks in marginal revenue while AMM curvature is strictly concave between kinks, $\text{Net\_USD}(S)$ is strictly concave on $[S_{\min}, S_{\text{cap}}]$ with potential optimum either at an exact L2 level exhaustion kink or strictly inside a level. The optimizer:
1. Constructs a deterministic union of log-spaced grid points, linear grid points, boundary points, and exact cumulative L2-level depth breakpoints inside $[S_{\min}, S_{\text{cap}}]$.
2. Evaluates all candidates, selects the highest-scoring feasible point $S_{(j^*)}$, and runs deterministic golden-section refinement on both adjacent intervals $[S_{(j^*-1)}, S_{(j^*)}]$ and $[S_{(j^*)}, S_{(j^*+1)}]$ (`40` iterations each, width $< 5 \times 10^{-9}$).
3. Returns `optimal_size_usd = 0.0` whenever the maximum feasible `net_usd <= 0.0` or fails acceptance checks.

### 3.9 Causal Stream Simulation & Lookahead Invariance

`simulate_cross_domain_stream(events, ...)` processes events strictly one by one in input order:
- Maintains strictly causal per-coin quote watermarks, cooldown timestamps, and causal EWMA annualized volatility (updated only from fresh in-order Core mid observations up to `timestamp_ms`, never from future bars).
- Never peeks at `events[i+1:]` for sizing, vol estimation, sorting, or PnL attribution at index `i`.
- Realized post-delay settlement auditing in any future shadow runner MUST book settled fills at arrival time $t_{\text{settle}} \ge t_i + \text{delay\_ms}$, never back-dated to $t_i$.

---

## 4. Honest Failure Modes

1. **`CoreWriter` Queue Drops & Delay Bursts:** Asynchronous EVM->Core actions can experience congestion spikes well above nominal `delay_ms` or be silently dropped/rejected (`iocCancelRejected`, `marketOrderNoLiquidityRejected`), leaving an unhedged directional position on HyperEVM that bleeds volatility until unwound.
2. **Oracle / Mark / Mid Divergence:** HyperCore rejects orders outside oracle bands (`oracleRejected`) and triggers stops on mark price. For HIP-3 builder stock markets outside NYSE core hours (`09:30–16:00 ET`), the oracle tracks the venue's own book and snaps back when primary markets reopen (`GROUND_TRUTH.md` §1.1–1.2), creating phantom cross-domain basis traps.
3. **Thin HyperEVM Pools & Concentrated-Liquidity Cliffs:** EVM pools can hold very shallow depth outside a narrow active tick range $[P_a, P_b]$. Crossing an inactive tick cliff causes discontinuous slippage; competing searchers in the same EVM block can front-run or back-run the swap, leaving stale pool state by inclusion time.
4. **EVM Gas Spikes:** HyperEVM block congestion (especially during volatile markets when spreads widen most!) drives `gas_usd` sharply higher, wiping out small-to-medium notional arbs where fixed gas dominates bps edge.
5. **HIP-3 Builder Growth-Mode Expiry (10x Fee Cliff):** Builder deployers control growth mode with a 30-day cooldown (`GROUND_TRUTH.md` §1.1). When a market exits growth mode, HyperCore taker fees jump **10x from `0.9 bp` to `9.0 bp`**. Any arbitrage sleeve that relies on `0.9 bp` fees becomes sharply negative-EV immediately upon regime transition unless gated by live `growthMode` telemetry.
6. **Inventory & Cross-Domain Balance Drift:** One-sided flow (repeated `buy_evm_sell_core`) depletes USDC on HyperEVM and accumulates base/short perp exposure on HyperCore, forcing periodic spot/bridge rebalancing, funding payments (hourly on HyperCore, capped at `4%/h`), and margin-utilization risk (`MARGIN_MAX = 0.80`).
7. **Unified Account & Isolated-Only Builder Markets:** Builder markets on mainnet require a unified account in cross-margin mode; isolated-only builder markets have unmeasured unified-account margin reporting (`GROUND_TRUTH.md` §1.1) and must be excluded from any future shadow study.

---

## 5. Pre-Registration Kill Criteria & Research Gates (`GROUND_TRUTH.md` §5)

Before any HyperEVM <-> HyperCore strategy can advance from offline simulation to shadow/paper registration, it must survive **every** kill criterion below on recorded synchronized HyperEVM + HyperCore L2 tape:

1. **Causal & Lookahead Integrity (Hard Kill):** Any non-zero change at or before index $t$ when mutating events $> t$, or positive mean PnL on a shuffled-timestamp placebo control, kills the strategy immediately.
2. **L2 Realism vs. Mid-Fill Mirage (Hard Kill):** Any edge that is positive under mid fills but negative under full `walk_core_book` L2 execution is discarded as an execution mirage.
3. **HIP-3 Fee-Regime Robustness (Hard Kill):** For HIP-3 builder markets, if profitability exists *only* at `0.9 bp` growth taker fees and fails at `9.0 bp` standard fees, the sleeve MUST NOT trade without an explicit hard kill-switch checking live `growthMode == True` and must be evaluated separately from native perp (`4.5 bp`) / spot (`7.0 bp`) sleeves.
4. **Cost & Latency Double-Stress (Hard Kill):** Net PnL must remain strictly positive under **2x explicit costs** (`2x` fees + `2x` gas) AND **2x latency stress** (`2 * delay_ms`, `z_adverse >= 1.5`, `leg_fail_prob >= 0.05`).
5. **Quote Freshness & Book Depth Viability (Hard Kill):** Reject if $> 50\%$ of gross-profitable snapshots fail `thin_core_book` or `stale_quote`, or if capacity-capped net expected PnL falls below `$500/day` across the eligible universe.
6. **APEX Firm Research Gates (`PORTFOLIO_GATES`, `GROUND_TRUTH.md` §5):**
   - Minimum `>= 100` independent trades on development tape.
   - Development net Sharpe `> 0.75`, Profit Factor `> 1.2`, PSR `> 0.95`, Deflated Sharpe Ratio (DSR) `> 0.90` at the firm-wide trial count (`apex/trials.py`), bootstrap 95th-percentile max drawdown `< 25%`.
   - Single-use locked holdout (opened once via `HoldoutGuard`) must achieve net Sharpe `> 0.50` and stay positive under 2x cost and 2x latency stress.
7. **Governance Boundary:** Surviving all gates earns **only** a paper/shadow registration proposal. Real orders, key management, mainnet enablement, and capital allocation require explicit owner authorization and separate OMS design (`GROUND_TRUTH.md` §0.3).
