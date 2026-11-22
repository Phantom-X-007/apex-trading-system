# DRAFT Pre-Registration & Mathematical Specification: Solana Jito Atomic Bundle & Cross-Venue DEX/Perp Arbitrage Simulator (`solana_atomic_arb`)

> **Status:** Draft mathematical specification and offline causal simulator in `docs/pending/`. **Not yet registered in `docs/HL_EDGE.md`.** Zero live orders, zero wallets or keys, zero RPC or network I/O. Per `docs/GROUND_TRUTH.md` §5, this file must be reviewed and merged by the main agent before any historical or forward trial count is incremented, and passing any offline simulation gate does **not** authorize live capital or signing paths.

---

## 1. Scope, Clock Domains, and Units

This specification defines two strictly causal, offline arbitrage simulation engines for Solana spot DEX liquidity:

1. **Intra-Solana Atomic Cyclic Arbitrage** across constant-product (`cpmm`) and active-tick concentrated-liquidity (`clmm_band`) pools, funded by zero-fee (or fee-bearing) flash liquidity (e.g., Kamino / Marginfi) and settled via either **Jito atomic bundles** (off-chain revert protection, zero failed-tx burn) or **non-atomic public priority-fee transactions** (positive on-chain revert burn).
2. **Cross-Venue Solana DEX vs. Hyperliquid Perp Basis Arbitrage**, enforcing full Hyperliquid L2 order-book walks (strictly prohibiting mid-price fills), Hyperliquid base-tier taker fees (`4.5 bp`, `docs/GROUND_TRUTH.md` §1.1), Solana DEX impact and swap fees, Hyperliquid minimum notional (`$10`, `GROUND_TRUTH.md` §1.1), and a volatility-scaled settlement/bridge delay-drift penalty.

### 1.1 Units and Sign Conventions

| Quantity | Unit | Convention |
|---|---|---|
| Token reserves & swap quantities | Native token units | Strictly positive finite floats in research; any future venue-boundary accounting must use integer base units / `Decimal` (`GROUND_TRUTH.md` §0.2). |
| Notional, profit, fees, tips | USD (`float`) | Positive profit = net gain after all modeled fees, tips, and penalties. |
| Fees, basis, price impact | Basis points (`bp`) | $1\text{ bp} = 10^{-4}$. |
| Probabilities (`p_land`, `revert_prob`) | Dimensionless | $[0, 1]$. |
| Annualized volatility (`ann_vol`) | $\text{yr}^{-1/2}$ | 24/7 crypto calendar: $T_{\text{yr}} = 365 \times 86\,400 = 31\,536\,000\text{ s}$ (`GROUND_TRUTH.md` §1.2, §5). |
| Timestamps | Naive UTC epoch ms | Separate clock domains: `event_ms` (venue/slot timestamp) vs. `recv_ms` (local arrival timestamp). Never mixed (`GROUND_TRUTH.md` §0.2, §6.1). |
| Swap direction (`zero_for_one`) | Boolean | `True`: sell `token0`, receive `token1` (spot rate $P_{0\to 1} = \text{token1}/\text{token0}$). `False`: sell `token1`, receive `token0` ($P_{1\to 0} = 1 / P_{0\to 1}$). |
| Raw cross-venue basis | `bp` | $\text{raw\_mid\_basis\_bp} = 10^4 \cdot (P_{\text{hl,mid}} / P_{\text{sol}} - 1)$. Positive means HL perp trades rich to Solana DEX spot. |

---

## 2. Multi-Hop Solana DEX Swap Mathematics

Let a pool have token pair $(\text{token0}, \text{token1})$ and swap fee rate $f = \text{fee\_bp} \times 10^{-4} \in [0, 1)$. For any gross input $\Delta u > 0$, the effective post-fee input entering the bonding curve is:

$$\Delta u_{\text{eff}} = \Delta u \cdot (1 - f)$$

### 2.1 Constant-Product Market Maker (`pool_type = "cpmm"`)

Reserves $(R_0, R_1) > 0$. For input reserve $R_{\text{in}}$ and output reserve $R_{\text{out}}$ (determined by `zero_for_one`):

- Pre-fee marginal spot price (output per unit input):
  $$P_{\text{spot}} = \frac{R_{\text{out}}}{R_{\text{in}}}$$
- Constant-product invariant $(R_{\text{in}} + \Delta u_{\text{eff}})(R_{\text{out}} - \Delta v) = R_{\text{in}} R_{\text{out}}$ yields exact output:
  $$\Delta v = \frac{R_{\text{out}} \cdot \Delta u_{\text{eff}}}{R_{\text{in}} + \Delta u_{\text{eff}}}$$
- Effective execution price (net of fee and curve impact):
  $$P_{\text{eff}} = \frac{\Delta v}{\Delta u}$$
- Curve price impact (excluding the explicit pool fee $f$, so $\lim_{\Delta u \to 0^+} \text{impact} = 0$):
  $$\text{price\_impact\_bp} = 10^4 \cdot \left(1 - \frac{\Delta v / \Delta u_{\text{eff}}}{P_{\text{spot}}}\right) = 10^4 \cdot \frac{\Delta u_{\text{eff}}}{R_{\text{in}} + \Delta u_{\text{eff}}}$$
- `exhausted_band = False` (CPMM liquidity spans $(0, \infty)$).

### 2.2 Concentrated-Liquidity Active-Tick Slice (`pool_type = "clmm_band"`)

Within an active tick band $[P_a, P_b]$ (where $P = \text{token1}/\text{token0}$), define square-root prices $0 < s_a \le s \le s_b$ with $s_a < s_b$ and constant active liquidity $L > 0$.

- Virtual reserves at current $s = \sqrt{P}$:
  $$x_{\text{virt}} = \frac{L}{s}, \qquad y_{\text{virt}} = L \cdot s, \qquad x_{\text{virt}} \cdot y_{\text{virt}} = L^2$$
- Real (available) token reserves inside the active slice:
  $$x_{\text{real}} = L \left(\frac{1}{s} - \frac{1}{s_b}\right), \qquad y_{\text{real}} = L (s - s_a)$$

**Case A (`zero_for_one = True`, selling `token0` for `token1`, $s$ decreases toward $s_a$):**
- Pre-fee marginal spot price: $P_{\text{spot}} = s^2$.
- Maximum effective `token0` input absorbable inside $[s_a, s]$:
  $$\Delta x_{\text{eff,max}} = L \left(\frac{1}{s_a} - \frac{1}{s}\right)$$
- If $\Delta u_{\text{eff}} \le \Delta x_{\text{eff,max}}$ and $\Delta x_{\text{eff,max}} > 0$ (`exhausted_band = False`):
  $$s' = \frac{L \cdot s}{L + s \cdot \Delta u_{\text{eff}}}, \qquad \Delta v = L (s - s') = \frac{y_{\text{virt}} \cdot \Delta u_{\text{eff}}}{x_{\text{virt}} + \Delta u_{\text{eff}}}$$
  $$\text{price\_impact\_bp} = 10^4 \cdot \left(1 - \frac{s'}{s}\right) = 10^4 \cdot \frac{\Delta u_{\text{eff}}}{x_{\text{virt}} + \Delta u_{\text{eff}}}$$
- If $\Delta u_{\text{eff}} > \Delta x_{\text{eff,max}}$ or $\Delta x_{\text{eff,max}} = 0$ (`exhausted_band = True`, **conservative cap clamping**):
  - Output is clamped at real available liquidity inside the band: $\Delta v = y_{\text{real}} = L (s - s_a)$.
  - Consumed gross input is $\Delta u_{\text{used}} = \Delta x_{\text{eff,max}} / (1 - f)$; excess $\Delta u_{\text{unfilled}} = \Delta u - \Delta u_{\text{used}}$ receives zero additional output (never fabricates unmodeled liquidity in adjacent ticks).
  - Effective price $P_{\text{eff}} = \Delta v / \Delta u$, and curve price impact $10^4 \cdot \left(1 - \frac{\Delta v}{\Delta u_{\text{eff}} \cdot P_{\text{spot}}}\right)$ remains continuous at $\Delta x_{\text{eff,max}}$ and monotonically increasing into $[0, 10^4]\text{ bp}$.

**Case B (`zero_for_one = False`, selling `token1` for `token0`, $s$ increases toward $s_b$):**
- Pre-fee marginal spot price: $P_{\text{spot}} = 1 / s^2$.
- Maximum effective `token1` input absorbable inside $[s, s_b]$:
  $$\Delta y_{\text{eff,max}} = L (s_b - s)$$
- If $\Delta u_{\text{eff}} \le \Delta y_{\text{eff,max}}$ and $\Delta y_{\text{eff,max}} > 0$ (`exhausted_band = False`):
  $$s' = s + \frac{\Delta u_{\text{eff}}}{L}, \qquad \Delta v = L \left(\frac{1}{s} - \frac{1}{s'}\right) = \frac{x_{\text{virt}} \cdot \Delta u_{\text{eff}}}{y_{\text{virt}} + \Delta u_{\text{eff}}}$$
  $$\text{price\_impact\_bp} = 10^4 \cdot \left(1 - \frac{s}{s'}\right) = 10^4 \cdot \frac{\Delta u_{\text{eff}}}{y_{\text{virt}} + \Delta u_{\text{eff}}}$$
- If $\Delta u_{\text{eff}} > \Delta y_{\text{eff,max}}$ or $\Delta y_{\text{eff,max}} = 0$ (`exhausted_band = True`):
  - Output clamped at $\Delta v = x_{\text{real}} = L \left(\frac{1}{s} - \frac{1}{s_b}\right)$, with the same conservative unfilled-input accounting and continuous curve impact.

**Limiting invariant:** As $s_a \to 0^+$ and $s_b \to +\infty$, `clmm_band` converges identically to `cpmm` with $(R_0, R_1) = (L/s, L \cdot s)$.

### 2.3 Multi-Hop Route Composition

For an $m$-hop route with token continuity $\text{out}_k = \text{in}_{k+1}$ for all $k = 0, \dots, m - 2$, recursively apply $a_{k+1} = \text{hop}_k(a_k)$ starting from $a_0 = \text{amount\_in}$:

- Route output: $\text{amount\_out} = a_m$.
- Route marginal spot price: $P_{\text{spot,route}} = \prod_{k=0}^{m-1} P_{\text{spot}, k}$.
- Route cumulative fee retention: $F_{\text{route}} = \prod_{k=0}^{m-1} (1 - f_k)$.
- Route effective price: $P_{\text{eff,route}} = a_m / a_0$.
- Route curve price impact:
  $$\text{price\_impact\_bp}_{\text{route}} = 10^4 \cdot \operatorname{clip}\!\left(1 - \frac{P_{\text{eff,route}}}{F_{\text{route}} \cdot P_{\text{spot,route}}},\; 0,\; 1\right)$$
- `exhausted_band` is `True` iff any constituent hop exhausted its active CLMM band.
- A route is **cyclic** (`is_cycle = True`) iff $\text{in}_0 = \text{out}_{m-1}$.

---

## 3. Flash Liquidity & Jito Atomic Bundle Tip Auction Economics

Consider a cyclic route starting and ending in USD-denominated quote collateral (e.g., USDC) with flash-borrowed principal $B > 0$ (USD):

1. **Gross cyclic profit** (already net of all DEX pool fees and curve impacts):
   $$\Pi_{\text{gross}}(B) = a_m(B) - B$$
2. **Flash liquidity fee** (Kamino / Marginfi atomic flash loans charge $f_{\text{flash}} = 0\text{ bp}$ when repaid inside the same transaction; parameterized via `flash_fee_bp >= 0` for protocol fee changes or alternative lenders):
   $$C_{\text{flash}}(B) = B \cdot \frac{\text{flash\_fee\_bp}}{10\,000}$$
3. **Pre-tip surplus** after base Solana signature & compute-unit fee $C_{\text{base}}$ (`base_fee_usd`):
   $$S(B) = \Pi_{\text{gross}}(B) - C_{\text{flash}}(B) - C_{\text{base}}$$

Any non-cyclic route or route with $S(B) \le 0$ is rejected before submission.

### 3.1 Jito Atomic Bundle Mode (`mode = "jito_bundle"`)

The bundle packages `[flash_borrow, swap_1, ..., swap_m, flash_repay, profit_guard, jito_tip_transfer]` atomically. Let $\tau \in [0, 1]$ (`jito_tip_frac`) be the tip share of pre-tip surplus and $P_{\text{land}}(\tau) \in [0, 1]$ be the probability the bundle wins the slot auction:

- Conditional tip paid **only if the bundle lands and succeeds**:
  $$T(B) = \tau \cdot S(B)$$
- Realized net profit conditional on landing:
  $$\Pi_{\text{land}}(B) = S(B) - T(B) = (1 - \tau) \cdot S(B) = \Pi_{\text{gross}}(B) - C_{\text{flash}}(B) - C_{\text{base}} - T(B)$$
- Cost on bundle drop or on-chain revert (probability $1 - P_{\text{land}}(\tau)$):
  $$C_{\text{drop}} = 0 \qquad \textbf{(zero failed-tx gas/tip burn)}$$
- Expected USD profit:
  $$\mathbb{E}[\Pi_{\text{jito}}(B)] = P_{\text{land}}(\tau) \cdot \big(\Pi_{\text{gross}}(B) - C_{\text{flash}}(B) - C_{\text{base}} - T(B)\big)$$

Optional parametric tip-auction landing probability (Tullock / Hill contest curve):
$$P_{\text{land}}(\tau;\; \tau_{50}, k, p_{\max}) = p_{\max} \cdot \frac{\tau^k}{\tau^k + \tau_{50}^k}$$
which satisfies $P_{\text{land}}(0) = 0$, strictly increasing in $\tau$, and produces an interior optimal tip share $\tau^* \in (0, 1)$.

### 3.2 Non-Atomic Public Priority-Fee Mode (`mode = "public_tx"`)

Without Jito off-chain revert filtering, a transaction submitted to the public TPU attaches an upfront priority fee $F_{\text{prio}} \ge 0$ (defaulting to the apples-to-apples bid $F_{\text{prio}} = \tau \cdot \max(S(B), 0)$). When the transaction is included on-chain (probability $P_{\text{land}}$), state contention causes an on-chain revert with conditional probability $r = \text{revert\_prob} \in [0, 1]$:

- Inclusion & success (probability $P_{\text{land}} (1 - r)$): earns $S(B) - F_{\text{prio}}$.
- Inclusion & on-chain revert (probability $P_{\text{land}} \cdot r$): swaps and flash borrow revert atomically, **but** the validator still deducts $C_{\text{base}} + F_{\text{prio}}$.
- Expected revert burn:
  $$L_{\text{revert}}(B) = P_{\text{land}} \cdot r \cdot (C_{\text{base}} + F_{\text{prio}})$$
- Expected USD profit:
  $$\mathbb{E}[\Pi_{\text{public}}(B)] = P_{\text{land}} (1 - r) (S(B) - F_{\text{prio}}) - P_{\text{land}} \cdot r \cdot (C_{\text{base}} + F_{\text{prio}})$$

Under identical `(p_land, jito_tip_frac, base_fee_usd)` whenever $S(B) > 0$, $P_{\text{land}} > 0$, and $r > 0$:
$$\mathbb{E}[\Pi_{\text{jito}}(B)] - \mathbb{E}[\Pi_{\text{public}}(B)] = P_{\text{land}} \cdot r \cdot \big(S(B) + C_{\text{base}}\big) > 0$$
Under high contention (e.g., $\tau \ge 0.5$ and $r \ge 0.5$), public priority-fee submission flips strictly negative EV ($\mathbb{E}[\Pi_{\text{public}}] < 0$) while Jito atomic bundles remain strictly positive EV. Trades with $\mathbb{E}[\Pi] \le 0$ are rejected.

### 3.3 Deterministic Borrow-Size Optimization

For any composition of `cpmm` and `clmm_band` hops, the route output $a_m(B)$ is concave in $B > 0$ (strictly concave Möbius composition inside active bands, flat above the first band-exhaustion threshold). Hence $S(B)$ is globally unimodal on $[B_{\min}, B_{\max}]$, and whenever any positive-EV size exists, $\mathbb{E}[\Pi(B)]$ is an affine non-decreasing transformation of $S(B)$. A deterministic log-spaced bracket scan (augmented with exact hop-0 CLMM cap boundary when present) followed by 60-step golden-section refinement locates the global maximizer $B^*$ to $< 10^{-11}$ relative bracket width without gradient overshoot at CLMM kinks.

---

## 4. Cross-Venue Solana DEX vs. Hyperliquid Perp Basis Arbitrage

Given a coin with Solana DEX spot reference $P_{\text{sol}} > 0$, one-way Solana curve impact $\iota_{\text{sol}} = \text{sol\_impact\_bp} \times 10^{-4} \ge 0$, Hyperliquid L2 order book $(\text{bids}, \text{asks})$, notional size $U = \text{size\_usd} \ge \$10$ (`MIN_ORDER_USD`), taker fees $(\text{hl\_fee\_bp}, \text{sol\_fee\_bp})$, bridge/settlement delay $\Delta t = \text{transfer\_delay\_s} \ge 0$, annualized volatility $\sigma_{\text{ann}} \ge 0$, and adverse-drift multiplier $z \ge 0$:

### 4.1 Executable Two-Sided L2 Walk (No Mid Fills)

1. Reject if the HL L2 book is empty, crossed ($\text{best\_bid} \ge \text{best\_ask}$), or $U < \$10$.
2. **Direction 1 (`"buy_sol_sell_hl"` — long Solana DEX spot, short HL perp):**
   - Effective Solana buy price: $P_{\text{sol}}^{\text{buy}} = P_{\text{sol}} (1 + \iota_{\text{sol}})$.
   - Base quantity acquired: $Q = U / P_{\text{sol}}^{\text{buy}}$.
   - Walk HL L2 **bids** from best bid downward until exact base quantity $Q$ is filled (reject direction if total bid depth $< Q$). Let $P_{\text{hl}}^{\text{bid,vwap}}$ be the exact volume-weighted fill price.
   - Gross executable edge:
     $$g_{\text{buy\_sol}} = 10^4 \cdot \left(\frac{P_{\text{hl}}^{\text{bid,vwap}}}{P_{\text{sol}}^{\text{buy}}} - 1\right)$$
3. **Direction 2 (`"sell_sol_buy_hl"` — sell Solana DEX spot, long HL perp):**
   - Walk HL L2 **asks** from best ask upward until exact USD notional $U$ is spent (reject direction if total ask notional $< U$). Let $P_{\text{hl}}^{\text{ask,vwap}}$ be the exact VWAP fill price and $Q = U / P_{\text{hl}}^{\text{ask,vwap}}$.
   - Effective Solana sell price: $P_{\text{sol}}^{\text{sell}} = P_{\text{sol}} (1 - \iota_{\text{sol}})$.
   - Gross executable edge:
     $$g_{\text{sell\_sol}} = 10^4 \cdot \left(\frac{P_{\text{sol}}^{\text{sell}}}{P_{\text{hl}}^{\text{ask,vwap}}} - 1\right)$$
4. Select the executable direction with higher gross edge (reject if neither side has sufficient depth).

### 4.2 Delay-Drift Penalty and Net EV

Over a cross-chain bridge, rebalance, or settlement delay $\Delta t$ (seconds), unhedged basis/leg-timing adverse drift is penalized by:

$$D_{\text{bp}}(\Delta t, \sigma_{\text{ann}}, z) = 10^4 \cdot z \cdot \sigma_{\text{ann}} \sqrt{\frac{\Delta t}{31\,536\,000}}$$

Net executable edge (plus optional flat bridge relay fee $C_{\text{bridge}}$ expressed as $\text{bridge\_fee\_bp} = 10^4 \cdot C_{\text{bridge}} / U$):

$$\text{net\_edge\_bp} = g_{\text{best}} - \text{hl\_fee\_bp} - \text{sol\_fee\_bp} - D_{\text{bp}} - \text{bridge\_fee\_bp}$$
$$\text{net\_edge\_usd} = U \cdot \frac{\text{net\_edge\_bp}}{10\,000}$$

A dislocation is accepted iff `executable == True` and `net_edge_bp > 0`.

---

## 5. Strict Chronological Causality & Staleness Guard

The stream scanner (`scan_solana_stream`) consumes events in strictly non-decreasing `recv_ms` order in a single forward pass:

- Never reads events after index $t$; perturbing or deleting any event at $t' > t$ leaves every decision at $\le t$ bit-for-bit identical (`GROUND_TRUTH.md` §6.5).
- Rejects out-of-order `event_ms` regressions on the same `pool_id` or `coin` so delayed network packets cannot overwrite newer state.
- Enforces freshness on every pool or cross-venue quote participating in a signal at evaluation clock `now_ms = event.recv_ms`:
  $$\max(\text{now\_ms} - \text{snap.recv\_ms},\; \text{now\_ms} - \text{snap.event\_ms}) \le \text{max\_age\_ms}$$
  and optional slot-lag bound $\max(\text{slot}) - \min(\text{slot}) \le \text{max\_slot\_lag}$. Any stale leg forces rejection (`stale_pool` / `stale_quote`).

---

## 6. Honest Failure Modes (Unmodeled or Adversarial Risks)

1. **Slot-leader latency & propagation jitter:** Solana 400 ms slots and leader schedule handoffs mean a pool state read at `recv_ms` may already be 1–2 slots stale by the time a bundle reaches the active Jito block engine, collapsing $P_{\text{land}}(\tau)$ toward zero on contested pairs.
2. **Sandwich / JIT liquidity & stale-state adverse selection:** On-chain CLMM LPs can inject just-in-time liquidity or cancel/rebalance ticks within the same slot; non-atomic public transactions suffer severe sandwich extraction and revert fee burn.
3. **Liquidity fragmentation & multi-tick boundary risk:** Our `clmm_band` model conservatively clamps at the active tick boundary rather than walking arbitrary outer tick arrays; real optimal routing splits across Meteora DLMM, Orca Whirlpools, Raydium CLMM/CPMM, and Phoenix/OpenBook books simultaneously.
4. **Oracle lag & Hyperliquid funding/mark divergence:** Cross-venue Solana DEX vs. HL perp dislocations often reflect legitimate perp funding carry, mark-vs-oracle clamp mechanics, or temporary Hyperliquid ADL/margin pressure (`GROUND_TRUTH.md` §1.1) rather than risk-free arbitrage; convergence is not guaranteed within `transfer_delay_s`.
5. **Bridge congestion, depeg, and reorg risk:** Cross-chain rebalancing (Wormhole / CCTP / deBridge / CEX rails) exhibits heavy-tailed tail latencies (minutes to hours during congestion or guardian pauses) far worse than $\sqrt{\Delta t}$ Gaussian diffusion, plus wrapped-asset depeg and smart-contract risk.
6. **Inventory & margin fragmentation (cross-venue):** Holding pre-funded USDC + spot inventory on Solana AND USDC perp margin on Hyperliquid ties up working capital (opportunity cost) and exposes the HL leg to liquidation during violent spot-perp basis blowouts (`GROUND_TRUTH.md` §4).
7. **Winner's curse in Jito tip auctions:** Empirical $P_{\text{land}}(\tau)$ is endogenous to rival searchers' latency and private order flow; winning a bundle disproportionately occurs when the true state moved unfavorably or when a better-informed searcher declined to bid.

---

## 7. Pre-Registration Discipline & Kill Criteria (`GROUND_TRUTH.md` §5)

Before any historical tape replay or live read-only shadow measurement is promoted to a registered study in `docs/HL_EDGE.md`:

1. **Registration first:** The main agent merges this spec into `docs/HL_EDGE.md` and increments `REGISTRY_TRIALS` in `apex/trials.py` *before* any empirical dataset is scored.
2. **Holdout-once discipline:** Split recorded Solana slot snapshots and Hyperliquid L2 tape strictly chronologically (e.g., first 60% development, final 40% single-use holdout behind `HoldoutGuard` / `apex/validation/holdout.open_once`).
3. **Mandatory offline controls:**
   - **Future-perturbation causality check:** Mutating all events after $t$ produces zero change at $\le t$.
   - **Shuffled-timestamp / lagged-quote control:** Shifting either venue's timestamps by $+1$ to $+5$ seconds (or shuffling pool updates) must collapse net EV to $\le 0$; if not, a bug or lookahead is present.
   - **Double-cost & double-delay stress:** Strategy must remain net positive at $2\times$ fees (`hl_fee_bp`, `sol_fee_bp`, `base_fee_usd`) and $2\times$ `transfer_delay_s` (or $0.5\times P_{\text{land}}$ for Jito bundles).
4. **Hard Kill Criteria (reject immediately if ANY fails):**
   - **Jito atomic arb:** Fewer than 100 distinct positive-EV slots over a 14-day read-only shadow window, OR net simulated expected profit per slot after realistic empirical $P_{\text{land}}(\tau)$ (calibrated to observed Jito tip percentiles, $\tau \ge 0.75$) is $\le 0$, OR realized net profit under $2\times$ latency (+800 ms quote age) drops below zero.
   - **Solana-HL cross-venue basis:** Profit factor $\le 1.2$, DSR $\le 0.90$ against firm-wide `REGISTRY_TRIALS` (`GROUND_TRUTH.md` §5), fewer than 100 independent dislocation episodes (clustered by hour to prevent overlapping-window t-stat inflation), OR negative net return after realized HL funding paid over the convergence horizon and $2\times$ bridge delay drift.
   - **Operational / safety gate:** Any signing, key handling, RPC submission, or live capital deployment remains **strictly prohibited** without explicit owner authorization and a separate audited OMS design per `docs/GROUND_TRUTH.md` §0.3.
