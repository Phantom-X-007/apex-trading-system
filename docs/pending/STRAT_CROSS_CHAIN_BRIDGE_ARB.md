# Pre-Registration Math Spec: Cross-Chain Inventory + Flashloan Bridge Arbitrage & L2 Fragmentation Engine (`cross_chain_bridge_arb`)

**Status:** Pending pre-registration proposal (`docs/pending/STRAT_CROSS_CHAIN_BRIDGE_ARB.md`). Per `docs/GROUND_TRUTH.md` §5, this file does **not** edit `docs/HL_EDGE.md` or `apex/trials.py`; the main agent merges it and increments `REGISTRY_TRIALS` before any real-data holdout study is executed.

**Scope:** Pure offline deterministic planning, dislocation detection, route optimization, and strictly causal multi-chain simulation module (`apex/strategies/cross_chain_bridge_arb.py`) using Python stdlib + `numpy` + `scipy` only. Zero network calls, zero disk I/O, zero signing or private-key primitives. Every output carries `mode="DRY_RUN_PLAN_ONLY"`.

---

## 1. Economic Hypothesis & Zero-Bridge-Latency Atomic Spread Capture

### 1.1 Why Naive Cross-Chain Arbitrage Fails
Fragmented liquidity across Ethereum L1, Arbitrum, Base, Optimism, HyperEVM, and Solana produces frequent cross-chain price dislocations across stablecoins (`USDC`, `USDT`, `DAI`), liquid staking tokens (`wstETH`, `weETH`, `jitoSOL`, `kHYPE`), and major wrapped/native assets (`ETH`/`WETH`, `WBTC`/`cbBTC`, `SOL`).

A naive execution sequence — **buy $q$ units on Chain $A$ at $t=0$, bridge across finality window $\tau \in [10\text{ s},\, 900\text{ s}]$ (or $604{,}800\text{ s}$ on canonical L2$\to$L1 exits), then sell on Chain $B$ at $t=\tau$** — is *not* arbitrage; it is unhedged directional price exposure during bridge lockup:

1. **Price-Drift / Finality Risk:** Under geometric Brownian motion with annualized volatility $\sigma_{\text{ann}}$, the asset price on Chain $B$ drifts over lockup $\tau$ by $\Delta P / P \sim \mathcal{N}(0, \sigma_{\text{ann}}^2 \tau / T_{\text{yr}})$, where $T_{\text{yr}} = 365 \times 86{,}400 = 31{,}536{,}000\text{ s}$. At confidence multiplier $z$ (default $z = 1.645$ for 95% one-sided adverse drift, or $z = 1.0$ for $1\sigma$), the adverse finality-drift risk per unit notional is:
   $$c_{\text{drift}}(\tau) = z \cdot \sigma_{\text{ann}} \cdot \sqrt{\frac{\tau}{T_{\text{yr}}}}.$$
   For $\text{ETH}$ with $\sigma_{\text{ann}} = 0.65$ and $z = 1.645$:
   - At $\tau = 15\text{ s}$ (Across / fast intent): $c_{\text{drift}} \approx 7.37\text{ bp}$.
   - At $\tau = 900\text{ s}$ (15 min finality): $c_{\text{drift}} \approx 57.1\text{ bp}$ — wiping out typical 15–40 bp L2 dislocations.
   - At $\tau = 604{,}800\text{ s}$ (7-day canonical L2$\to$L1 challenge): $c_{\text{drift}} \approx 1{,}481\text{ bp}$ (14.8%).
2. **Dislocation Decay & Competition:** Competing pre-positioned market makers close the spread on Chain $B$ within seconds, long before a bridged transfer settles.
3. **Unamortized Bridge Fixed Gas:** Paying per-trade bridge gas $F$ on every individual fill destroys small-to-medium L2 fills.

### 1.2 Institutional Solution: Pre-Positioned Multi-Chain Inventory + 0-bp Local Flashloans + Asynchronous Batch Rebalancing
Instead of bridging inside the latency path of the trade, APEX pre-positions base asset inventory $I_c$ and quote numeraire inventory $Q_c$ across supported chains $c \in \{\text{ethereum}, \text{arbitrum}, \text{base}, \text{optimism}, \text{hyperevm}, \text{solana}\}$:

1. **Instantaneous Dual-Chain Execution ($t = 0$):**
   When Chain $A$ trades below Chain $B$, APEX simultaneously buys $q$ base units on Chain $A$ (spending Chain $A$'s pre-positioned quote `USDC`) and sells $q$ base units on Chain $B$ (delivering Chain $B$'s pre-positioned base units).
   - Net base inventory delta across the global book is identically zero: $(+q) + (-q) = 0$.
   - Directional bridge-latency exposure is eliminated; only residual dual-chain execution synchronization latency $\tau_{\text{sync}} \ll \tau_{\text{bridge}}$ (typically $0.5\text{--}2.0\text{ s}$) remains:
     $$c_{\text{sync}} = z_{\text{sync}} \cdot \sigma_{\text{ann}} \cdot \sqrt{\frac{\tau_{\text{sync}}}{T_{\text{yr}}}}.$$
2. **0-bp Local Flashloan Amplification (Same-Chain Atomic Boundary):**
   Flashloans must be repaid atomically within a **single** chain's block/slot; they cannot bridge across chains. Within Chain $A$ (or Chain $B$), APEX can pair pre-positioned inventory with **0-bp local flashloan liquidity** (`Balancer V3` `0.0 bp`, `Morpho Blue` `0.0 bp`, `Uniswap V4` flash accounting `0.0 bp`, `HyperEVM Flash` `0.0 bp`, with `Aave V3` `5.0 bp` fallback) to:
   - Execute atomic local collateral-backed borrow/swap amplification (flash-borrow quote on Chain $A$ at 0 bp $\to$ buy discounted base on Pool $A$ $\to$ post base as local lending collateral / borrow quote to repay the 0-bp flashloan atomically, while selling pre-positioned base on Chain $B$), subject strictly to verified `local_credit_headroom_usd` and paying the local debt-carry rate over the rebalance horizon; or
   - Amplify intra-chain multi-pool fragmentation conversion legs without paying 5–9 bp flashloan fees.
   Any flash-amplified borrow is tracked explicitly as an on-chain liability (`borrowed_quote_usd`) repaid upon rebalance settlement — never treated as free capital.
3. **Asynchronous Optimal Batch Rebalancing:**
   Repeated fills in one direction shift base units toward Chain $A$ and quote units toward Chain $B$. Rather than bridging after every fill, APEX accumulates inventory skew $\Delta I_c = I_c - I_c^{\star}$ until an optimal batch size $Q^*$ is reached, then dispatches a single lowest-total-cost bridge transfer across the optimal rail (`CCTP`, `Across`, `Stargate`, `HyperCore-HyperEVM Native`, or `Canonical`).

---

## 2. Exact Mathematical Specifications

### 2.1 Global Units, Conventions & Causal Discipline (`docs/GROUND_TRUTH.md` §0, §2, §6)
- **Timestamps:** Naive UTC epoch milliseconds (`timestamp_ms`). Every `ChainPoolQuote` carries its block/exchange event timestamp. At decision clock `as_of_ms`, any quote with `timestamp_ms > as_of_ms` (future data) or `as_of_ms - timestamp_ms > max_quote_age_ms` (stale data) or missing/non-positive timestamp is rejected fail-closed. Pairs whose buy and sell quote timestamps diverge by `|t_buy - t_sell| > max_clock_skew_ms` are rejected.
- **Basis points:** $1\text{ bp} = 10^{-4}$, divisor $10{,}000$.
- **Year basis:** 24/7 crypto calendar, $T_{\text{yr}} = 365 \times 86{,}400 = 31{,}536{,}000\text{ s}$.
- **Minimum order notional:** Both buy and sell legs must individually satisfy $N_{\text{buy}}, N_{\text{sell}} \ge \$10.0$ (`MIN_ORDER_USD`, aligned with `docs/GROUND_TRUTH.md` §1.1).
- **No mid fills:** Every leg executes along its exact constant-product curve (`x * y = k`) or exact multi-level L2 orderbook walk with adverse DEX/taker fee applied.

### 2.2 Dual-Chain Execution Curves & Exact Optimal Trade Sizing
Let Chain $A$ be the buy chain and Chain $B$ be the sell chain for $q > 0$ matched base units.

#### Constant-Product AMM (CPMM) Legs
Let Pool $A$ have reserves $(x_A, y_A) = (\text{reserve\_quote}_A, \text{reserve\_base}_A)$ and fee multiplier $\gamma_A = 1 - f_A$ ($f_A = \text{dex\_fee\_bp}_A / 10^4$). Let Pool $B$ have reserves $(x_B, y_B)$ and $\gamma_B = 1 - f_B$.

- **Exact quote USD required to buy $q \in (0, y_A)$ base units on Pool $A$:**
  $$\Delta x_A(q) = \frac{x_A \cdot q}{\gamma_A (y_A - q)}, \qquad \Delta x_A'(q) = \frac{x_A y_A}{\gamma_A (y_A - q)^2} > 0, \qquad \Delta x_A''(q) = \frac{2 x_A y_A}{\gamma_A (y_A - q)^3} > 0.$$
  Zero-size effective ask: $P_A^{\text{ask}}(0) = \frac{x_A}{\gamma_A y_A}$. Pure curve slippage (bp):
  $$\text{slip}_{A,\text{bp}}(q) = \left(\frac{\Delta x_A(q) / q}{P_A^{\text{ask}}(0)} - 1\right) \times 10^4 = \frac{q}{y_A - q} \times 10^4.$$

- **Exact quote USD received from selling $q > 0$ base units on Pool $B$:**
  $$\Delta x_B(q) = \frac{\gamma_B x_B \cdot q}{y_B + \gamma_B q}, \qquad \Delta x_B'(q) = \frac{\gamma_B x_B y_B}{(y_B + \gamma_B q)^2} > 0, \qquad \Delta x_B''(q) = -\frac{2 \gamma_B^2 x_B y_B}{(y_B + \gamma_B q)^3} < 0.$$
  Zero-size effective bid: $P_B^{\text{bid}}(0) = \gamma_B \frac{x_B}{y_B}$. Pure curve slippage (bp):
  $$\text{slip}_{B,\text{bp}}(q) = \left(1 - \frac{\Delta x_B(q) / q}{P_B^{\text{bid}}(0)}\right) \times 10^4 = \frac{\gamma_B q}{y_B + \gamma_B q} \times 10^4.$$

#### L2 Orderbook Legs
When a `ChainPoolQuote` provides L2 depth `(bids, asks)` sorted descending / ascending by price:
- **Buy $q$ base units across `asks`:** walk cumulative fill $q = \sum_i s_i^{\text{fill}}$ with raw cost $C_{\text{raw}}(q) = \sum_i p_i^{\text{ask}} s_i^{\text{fill}}$ and adverse taker fee:
  $$\Delta x_A(q) = C_{\text{raw}}(q) \cdot (1 + f_A).$$
- **Sell $q$ base units across `bids`:** walk cumulative fill $q = \sum_j s_j^{\text{fill}}$ with raw proceeds $R_{\text{raw}}(q) = \sum_j p_j^{\text{bid}} s_j^{\text{fill}}$ and adverse taker fee:
  $$\Delta x_B(q) = R_{\text{raw}}(q) \cdot (1 - f_B).$$
If $q$ exceeds total available ask or bid depth, the size is strictly infeasible (never extrapolated or fabricated).

#### Net Objective Function & Strict Concavity
Let $\alpha \ge 0$ be the sum of proportional trade friction rates applied to deployed buy notional $\Delta x_A(q)$:
$$\alpha = c_{\text{rebal}}^{\star} + c_{\text{opp,cycle}} + c_{\text{sync}} + \phi_{\text{fl,eff}},$$
where:
- $c_{\text{rebal}}^{\star}$ is the amortized optimal batch bridge rebalance rate per USD,
- $c_{\text{opp,cycle}} = r_{\text{opp}} \cdot \frac{\tau_{\text{hold}}}{T_{\text{yr}}}$ is the opportunity cost of posted cross-chain inventory over the expected inventory turn horizon $\tau_{\text{hold}}$,
- $c_{\text{sync}} = z_{\text{sync}} \cdot \sigma_{\text{ann}} \sqrt{\tau_{\text{sync}} / T_{\text{yr}}}$ is dual-chain execution synchronization leg risk,
- $\phi_{\text{fl,eff}}$ is the effective local flashloan fee rate (`0.0` for Balancer V3 / Morpho Blue / Uniswap V4, plus any local borrow-carry rate on the flash-amplified slice only).

Let $S_{\text{pen}}(q) \ge 0$ be the convex inventory skew penalty (Section 2.3), and $G_{\text{fixed}} = G_A + G_B + G_{\text{blob}}$ be the fixed local gas plus L1 data-availability blob surcharge on both chains. Then:
$$\Pi_{\text{net}}(q) = \Delta x_B(q) - (1 + \alpha)\Delta x_A(q) - S_{\text{pen}}(q) - G_{\text{fixed}}.$$

Because $\Delta x_B(q)$ is concave, $-\Delta x_A(q)$ is concave, and $-S_{\text{pen}}(q)$ is concave, $\Pi_{\text{net}}(q)$ is **globally concave** on $[0, q_{\max}]$ (and strictly concave for CPMM legs).

#### Closed-Form Cancellation-Free Analytical Optimum (CPMM–CPMM, $\kappa_{\text{skew}} = 0$)
Define the friction-adjusted marginal spread ratio at $q = 0$:
$$R = \frac{\gamma_A \gamma_B}{1 + \alpha} \cdot \frac{x_B / y_B}{x_A / y_A} = \frac{\gamma_A \gamma_B}{1 + \alpha} \cdot \frac{P_B}{P_A}.$$
- If $R \le 1$: no positive size clears round-trip fees and amortized rebalance costs ($q^* = 0$).
- If $R > 1$: setting $\Pi_{\text{net}}'(q) = 0$ yields the exact, unique, scale-invariant, cancellation-free analytical global maximizer:
  $$q^* = \frac{y_A y_B \cdot \dfrac{R - 1}{\sqrt{R} + 1}}{y_B \sqrt{R} + \gamma_B y_A} \in (0, y_A).$$
Clamping to physical inventory, pool depth, and optional local flashloan headroom $[0, q_{\max}]$ gives the exact constrained optimum $\min(q^*, q_{\max})$. When quadratic skew penalty $\kappa_{\text{skew}} > 0$ or L2 books are present, bounded concave optimization (`scipy.optimize.minimize_scalar` plus exact L2 depth-kink inspection) recovers the exact global optimum on $[0, q_{\max}]$.

---

### 2.3 Inventory Skew Penalty & Optimal Batch Bridge Rebalancing

#### Multi-Chain Inventory Imbalance Vector
For canonical asset $X$ across $N$ chains $c \in \{1, \dots, N\}$, define available inventory $I_c \ge 0$, target inventory $I_c^{\star} \ge 0$, minimum safety buffer $I_{c,\min} \ge 0$, and imbalance vector:
$$\Delta I_c = I_c - I_c^{\star}, \qquad \sum_{c=1}^{N} I_c(t) + \sum_{m \in \mathcal{T}(t)} U_m^{\text{in-transit}} + U_{\text{fee\_sink}}(t) = I_{\text{total}}(0),$$
where $\mathcal{T}(t)$ is the set of bridge transfers currently in flight at time $t$ (`depart_ts_ms <= t < arrival_ts_ms`).

To penalize trades that push an already-imbalanced chain deeper into skew (while imposing zero penalty when a trade naturally rebalances skew back toward $I_c^{\star}$), define the marginal quadratic skew penalty for buying $q$ on Chain $A$ (increasing $\Delta I_A$) and selling $q$ on Chain $B$ (decreasing $\Delta I_B$):
$$S_{\text{pen}}(q) = \frac{\kappa_{\text{skew}}}{2} P_{\text{ref}} \left[ \frac{\max(0, \Delta I_A + q)^2 - \max(0, \Delta I_A)^2}{\max(I_A^{\star}, \epsilon)} + \frac{\max(0, -\Delta I_B + q)^2 - \max(0, -\Delta I_B)^2}{\max(I_B^{\star}, \epsilon)} \right],$$
where $\kappa_{\text{skew}} \ge 0$ is the dimensionless skew aversion coefficient (default `0.0005`, i.e., `5 bp` at 100% skew). Notice that:
- If $\Delta I_A < 0$ (Chain $A$ is short base) and $q \le |\Delta I_A|$, the first term is identically $0$ (no skew penalty for relieving deficit!).
- $S_{\text{pen}}(q)$ is continuous, non-decreasing, and convex in $q$, preserving global concavity of $\Pi_{\text{net}}(q)$.

#### Optimal Dynamic Rebalancing Batch Threshold $Q^*$
Consider rebalancing notional $Q > 0$ (USD) over bridge route $r$ with:
- Fixed bridge gas + relayer base fee $F_r \ge 0$ (USD),
- Proportional bridge fee rate $b_r = \text{proportional\_fee\_bps}_r / 10^4 \ge 0$,
- Finality / lockup duration $\tau_r \ge 0$ (seconds),
- Finality drift risk rate $c_{\text{drift}}(r) = z \cdot \sigma_{\text{ann}} \sqrt{\tau_r / T_{\text{yr}}}$,
- In-transit capital lockup + protocol tier risk rate $c_{\text{lockup}}(r) = (r_{\text{opp}} + r_{\text{tier},r}) \cdot (\tau_r / T_{\text{yr}})$,
- Annualized cross-chain inventory drift flow rate $\Lambda_{\text{flow}} > 0$ (USD/year),
- Annualized opportunity cost of posted buffer capital $r_{\text{opp}} > 0$.

Holding an average batch buffer of $Q/2$ over cycle interval $T_{\text{cycle}} = Q / \Lambda_{\text{flow}}$ incurs per-dollar inventory opportunity cost $\frac{r_{\text{opp}} Q}{2 \Lambda_{\text{flow}}}$. Minimizing total per-dollar rebalancing + inventory holding cost:
$$J_r(Q) = \frac{F_r + b_r Q + c_{\text{drift}}(r)\, Q + c_{\text{lockup}}(r)\, Q}{Q} + \frac{r_{\text{opp}} Q}{2 \Lambda_{\text{flow}}} = \frac{F_r}{Q} + b_r + c_{\text{drift}}(r) + c_{\text{lockup}}(r) + \frac{r_{\text{opp}} Q}{2 \Lambda_{\text{flow}}}.$$

Since $J_r''(Q) = 2 F_r / Q^3 > 0$ for all $Q > 0$, $J_r(Q)$ is strictly convex with unique global minimizer:
$$Q_r^* = \operatorname{clip}\!\left(\sqrt{\frac{2 F_r \Lambda_{\text{flow}}}{r_{\text{opp}}}},\; Q_{\min},\; L_r^{\max}\right),$$
where $L_r^{\max}$ is the route's bridge liquidity cap (`max_liquidity_usd`). Route selection (`optimize_bridge_rebalance_plan`) ranks candidate bridges by the full volatility-adjusted objective $J_r(Q)$ (including $c_{\text{drift}}(r) = z \sigma_{\text{ann}} \sqrt{\tau_r / T_{\text{yr}}}$ to penalize slow canonical locks). For delta-neutral instant inventory trade sizing (`detect_cross_chain_dislocations`), once the optimal route is selected, the amortized cash + lockup + batch-holding rate charged to the trade is:
$$c_{\text{rebal,cash}}^{\star} = \frac{F_r}{Q_r^*} + b_r + (r_{\text{opp}} + r_{\text{tier},r})\frac{\tau_r}{T_{\text{yr}}} + \frac{r_{\text{opp}} Q_r^*}{2 \Lambda_{\text{flow}}},$$
because asynchronous inventory relocation carries zero unhedged directional price drift (unlike naive buy$\to$bridge$\to$sell, which suffers the full $c_{\text{drift}}(r)$ plus unamortized fixed gas $F_r$).

#### Bridge Route Archetype Comparison (Indicative Default Parameters — Unverified Live Gas/Fees)
| Protocol | Typical Assets | Fixed Gas $F_r$ | Prop Fee $b_r$ | Finality $\tau_r$ | Risk Tier Rate | Typical Winner |
|---|---|---:|---:|---:|---:|---|
| **HyperCore–HyperEVM Native** | `USDC`, `HYPE` | `$0.10–$0.50` | `0.0 bp` | `15–60 s` | `0.50/yr` | HyperEVM $\leftrightarrow$ HyperCore / Arbitrum |
| **Circle CCTP** | `USDC` | `$0.40–$2.50` | `0.0 bp` | `20 s (V2)` / `900 s` | `0.60/yr` | Large USDC batches across L1/L2/Solana |
| **Across (Intent Relayer)** | `ETH`, `WETH`, `wstETH`, `USDC`, `WBTC` | `$0.50–$2.00` | `1.5–4.0 bp` | `10–30 s` | `1.50/yr` | Volatile majors (`ETH`/`WBTC`/`wstETH`) where finality drift dominates |
| **Stargate (LayerZero)** | `USDC`, `USDT`, `ETH` | `$1.00–$3.50` | `5.0–6.0 bp` | `120–300 s` | `2.50/yr` | `USDT` / multi-chain fallback when Across/CCTP unavailable |
| **Canonical L2 Bridge** | `ETH`, `USDC`, `USDT`, `wstETH` | `$16–$25` | `0.0 bp` | `900 s (L1→L2)` / `604,800 s (L2→L1)` | `1.00/yr` | Rarely optimal L2$\to$L1 due to 7-day challenge finality drift |

---

### 2.4 L2 Sequencer, Gas-Spike, Oracle & Bridge Finality Risk Gates (Fail-Closed)
Every dislocation evaluation and rebalance route check fails closed (`accepted=False` or route excluded) if any hard gate trips:

1. **Sequencer Liveness & Lag Gate:** `sequencer_live == False` (`sequencer_halted`) or `sequencer_lag_s > max_sequencer_lag_s` (`sequencer_stale`, default `30.0 s`).
2. **Causal Quote Freshness & Cross-Chain Clock Skew Gate:**
   - Missing/non-positive timestamp (`missing_quote_timestamp`),
   - Future timestamp `quote.timestamp_ms > as_of_ms` (`future_quote`),
   - Stale quote `as_of_ms - quote.timestamp_ms > max_quote_age_ms` (`stale_quote`, default `5_000 ms`),
   - Cross-chain skew `|t_buy - t_sell| > max_clock_skew_ms` (`cross_chain_clock_skew`, default `2_000 ms`).
3. **Oracle Liveness & Sanity Deviation Gate:** `oracle_live == False` (`oracle_halted`), `oracle_age_ms > max_oracle_age_ms` (`oracle_stale`), or when an oracle reference price is supplied, `|P_spot / P_oracle - 1| * 10^4 > max_oracle_deviation_bp` (`oracle_price_deviation`).
4. **L1 Blob Basefee (EIP-4844) & Local Gas-Spike Gate:** `l1_blob_basefee_gwei > max_l1_blob_basefee_gwei` (`l1_blob_basefee_spike`, default `100.0 gwei`) or combined local gas exceeding `max_total_local_gas_usd` (`gas_spike`).
5. **Bridge Liquidity Cap & Route Health Gate:** `route.active == False` (`bridge_route_halted`), `route.finality_seconds > max_finality_seconds` (`bridge_finality_too_slow`), or transfer notional exceeding `route.max_liquidity_usd` (`bridge_liquidity_cap_exceeded`).
6. **Minimum Buffer Retention Gate:** Rebalancing from Chain $c$ may NEVER reduce $I_c$ below `min_base_buffer` (or `min_quote_buffer_usd` for quote rebalancing).
7. **Zero Double-Spending In-Transit Lockup:** Funds debited into a bridge transfer at $t_0$ remain unspendable in `InTransitTransfer` until $t \ge t_0 + \tau_r \times 1000\text{ ms}$. Pending inbound transfers are deducted from residual chain deficits to prevent duplicate bridge dispatches.

---

### 2.5 Honest Edge Economics & Return on Deployed Inventory (RoDI)
Over a causal simulation spanning elapsed time $\Delta T = (t_{\text{end}} - t_{\text{start}}) / 1000\text{ s}$ with initial deployed cross-chain capital $K_0 > 0$:
$$\Pi_{\text{realized}} = \sum_{\text{trades}} (\Delta x_B - \Delta x_A) - \sum_{\text{trades}} (G_{\text{local}} + \text{Fee}_{\text{flash}}) - \sum_{\text{rebalances}} (F_r + C_{\text{prop},r}),$$
$$\Pi_{\text{economic}} = \Pi_{\text{realized}} - \sum_{k} K_{k-1} \cdot r_{\text{opp}} \cdot \frac{\Delta t_k}{T_{\text{yr}}},$$
$$\text{RoDI}_{\text{ann}} = \frac{\Pi_{\text{realized}}}{K_0} \cdot \frac{T_{\text{yr}}}{\Delta T}, \qquad \text{RoDI}_{\text{econ,ann}} = \frac{\Pi_{\text{economic}}}{K_0} \cdot \frac{T_{\text{yr}}}{\Delta T}.$$

---

## 3. Research Discipline, Controls & Promotion Gates (`docs/GROUND_TRUTH.md` §5, §6)

- **Registration:** Pre-registered here prior to any real historical tape/pool backtest. One cluster upon main-agent merge into `docs/HL_EDGE.md` and `REGISTRY_TRIALS` bump.
- **Mandatory Lookahead Shuffling Test (§6.5):** `tests/test_cross_chain_bridge_arb.py` verifies bit-for-bit invariance of all decisions, trades, rebalances, inventories, and PnL at timestamps $\le t_0$ when all future events $> t_0$ are scrambled or inverted.
- **Skepticism & Counterfactual Control (§6.3):** Every run reports naive-bridged counterfactual PnL alongside instant inventory PnL; future real-data validation must pass `PORTFOLIO_GATES` (`PF > 1.2`, `PSR > 0.95`, `DSR > 0.90` at firm trial count, bootstrap 95th-pct MaxDD `< 25%`, $\ge 100$ trades, positive at $2\times$ gas/bridge cost stress).
- **Operational Safety Boundary:** Strictly `DRY_RUN_PLAN_ONLY`. Zero wallet keys, zero signing, zero on-chain broadcasts; live execution requires explicit owner authorization and a separate OMS adapter.
