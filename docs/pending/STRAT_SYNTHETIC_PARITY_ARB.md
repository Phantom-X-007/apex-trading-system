# Pre-Registration & Mathematical Specification: `synthetic_parity_arb` — Edge #5: Put-Call-Forward Parity (Conversion / Reversal / Box) & Multi-Hop Finite-Depth L2 Triangular Arbitrage Engine

**Status:** DRAFT pre-registration only (`docs/pending/STRAT_SYNTHETIC_PARITY_ARB.md`). Not merged into `docs/HL_EDGE.md`, firm trial count in `apex/trials.py` unchanged, not executed on real market data or holdout periods, zero live order path.
**Implementation:** [`apex/strategies/synthetic_parity_arb.py`](../../apex/strategies/synthetic_parity_arb.py) (pure causal Python: stdlib + `numpy` only; zero I/O, zero network, zero key/wallet access; 100% strict JSON-safe outputs).
**Verification Suite:** [`tests/test_synthetic_parity_arb.py`](../../tests/test_synthetic_parity_arb.py) (offline deterministic math identities, fee-cap accuracy, finite-depth L2 walk & concave optimization, unchanged-state deduplication, stale/skew/unfilled-hop rejection, bit-for-bit lookahead shuffling invariance, and AST static zero-I/O/network/signing safety).

---

## 1. Executive Hypothesis & Economic Mechanism

Unlike directional or statistical-alpha sleeves whose edge depends on forecasting future returns, **Edge #5 (`synthetic_parity_arb`)** targets two pure **structural, model-free no-arbitrage dislocations** across crypto derivatives and multi-currency spot orderbooks:

1. **Mechanism A — Put-Call-Forward Parity (Conversion / Reversal) & Box Spread Arbitrage (Deribit / OKX / Bybit / Binance Options + Matching-Expiry Quarterly Futures):**
   - Retail and structured-product flows in crypto options frequently push calls or puts transiently away from European put-call-forward parity against the matching-expiry quarterly future, or distort implied risk-free term financing rates across adjacent strikes $(K_1, K_2)$.
   - Because European options and matching-expiry futures deliver a **deterministic, underlying-independent cash payoff at expiry $T$**, locking a Conversion (`Short Call + Long Put + Long Future`), Reversal (`Long Call + Short Put + Short Future`), or 4-leg Box Spread (`±(Call K1 - Put K1 - Call K2 + Put K2)`) eliminates delta, gamma, and vega exposure at expiry, capturing pure structural mispricing whenever executable bid/ask spreads clear all venue fees, option fee caps, and capital financing costs.
2. **Mechanism B — Multi-Hop Finite-Depth L2 Triangular & Cross-Stablecoin Arbitrage (`USDC -> BTC -> ETH -> USDC`, `USDT -> SOL -> USDC -> USDT`):**
   - Fragmented liquidity across base, cross, and stablecoin quote pairs (`BTC/USDC`, `ETH/BTC`, `ETH/USDC`; `SOL/USDT`, `SOL/USDC`, `USDC/USDT`) creates short-lived closed-cycle pricing inconsistencies during volatility bursts, large single-pair taker sweeps, and stablecoin depeg/re-peg ripples.
   - Real profitability cannot be estimated from top-of-book mid prices: it requires walking discrete finite L2 orderbook depth along every hop, enforcing conservative tick and lot quantization, optimizing starting notional over the resulting concave net-profit surface, and explicitly deducting per-leg taker/maker fees **plus** expected non-atomic leg-drop unwind cost measured on the opposite side of the live L2 books.

### Counterparties & Why Edge Persists Briefly
- **Options Parity / Box Counterparties:** Directional retail option buyers overpaying for upside call convexity during rallies or downside put protection during selloffs; structured-product vaults rolling strikes mechanically on fixed weekly/quarterly schedules; fragmented liquidity between options MMs and quarterly futures desks.
- **Triangular / Stablecoin Counterparties:** Single-pair aggressive taker orders sweeping one quote currency (e.g. `SOL/USDT` or `ETH/USDC`) faster than cross-pair market makers (`ETH/BTC`, `USDC/USDT`) cancel and re-quote.

---

## 2. Clock Domains, Causality & Venue Boundaries (`GROUND_TRUTH.md` §0, §1, §5, §6)

- **Time zone:** Naive UTC everywhere; timestamps are integer epoch milliseconds (`timestamp_ms`).
- **Clock domains never mixed (`GROUND_TRUTH.md §0.2`):**
  - Every quote leg carries its own exchange event timestamp `timestamp_ms`.
  - Stream frames carry an arrival/decision timestamp `frame.timestamp_ms`.
  - Any leg with `leg.timestamp_ms > frame.timestamp_ms` violates causality and is rejected immediately (`"future_quote"`).
  - Cross-leg skew $\Delta t_{\text{skew}} = \max_i t_i - \min_i t_i$ must satisfy $\Delta t_{\text{skew}} \le \text{max\_skew\_ms}$ (default `250 ms`); stale legs exceeding `max_quote_age_ms` relative to `frame.timestamp_ms` are rejected (`"stale_quote"`).
  - Out-of-order stream frames (`frame_t < last_stream_ts`) are rejected (`"out_of_order"`), never sorted forward.
- **No mid fills (`GROUND_TRUTH.md §6.2`):** Every buy executes strictly on asks and every sell executes strictly on bids, respecting finite depth, tick rounding, and lot truncation.
- **Venue verification caveats (`GROUND_TRUTH.md §1.2`):**
  - `order_path` is `"none"` in APEX for Deribit, OKX, Bybit, and Binance.
  - Per `apex/venue_profiles.py`, Deribit (5.0 / 0.0 bp perp), Binance USD-M (5.0 / 2.0 bp), OKX (5.0 / 2.0 bp), and Bybit (5.5 / 2.0 bp) fee schedules — and specifically **Deribit / CEX options fee schedules & margin rules** — are **UNVERIFIED** in this repository and must be confirmed against live venue fee pages and account tiers before any paper or live run.
  - Defaults in this engine (`0.0003` option rate with `12.5%` premium cap; `0.0005` futures taker / `0.0` maker) are configurable parameters for offline research only.
- **Annualization:** Crypto trades 24/7, so time-to-expiry $T$ uses a 365-day year ($T = \text{DTE} / 365.0$).

---

## 3. Mathematical Specification

### 3.1 Deribit / CEX Option Premium Fee Cap (`option_fee_usd`)

For underlying spot/index price $S > 0$, option execution price $P_{\text{exec}} \ge 0$, base underlying fee rate $\phi_{\text{opt}} \ge 0$ (default `0.0003` = 3.0 bps of spot), and maximum premium fee cap $\kappa_{\text{cap}} \ge 0$ (default `0.125` = 12.5% of option premium), the per-unit-underlying USD option fee is:

$$f_{\text{opt}}(S, P_{\text{exec}}) = \min\!\left(\phi_{\text{opt}} \cdot S,\; \kappa_{\text{cap}} \cdot P_{\text{exec}}\right)$$

For $q = N_{\text{contracts}} \cdot m$ units of underlying (where $m$ is `contract_multiplier`, default `1.0`), total USD fee is $q \cdot f_{\text{opt}}(S, P_{\text{exec}})$.
The cap binds whenever $P_{\text{exec}} < (\phi_{\text{opt}} / \kappa_{\text{cap}}) S$ (at defaults: $P_{\text{exec}} < 0.0024\, S$, i.e. 24 bps of spot — typical of short-dated OTM options).

---

### 3.2 Mechanism 1A: Put-Call-Forward Parity (Conversion & Reversal)

Let $C(K, T)$ and $P(K, T)$ be European call and put quotes at common strike $K > 0$ and expiry $T > 0$ (years), paired with a matching-expiry linear/USD quarterly future $F(T)$ settling to the same index $S_T$ at $T$. Under frictionless no-arbitrage with continuous discount/funding rate $r$:

$$C(K, T) - P(K, T) = \bigl(F(T) - K\bigr)\, e^{-rT}$$

Define the discount factor $D = e^{-rT}$, underlying contract quantity $q = N_{\text{contracts}} \cdot m$, and option-fee spot reference $S_{\text{ref}}$ (supplied `spot_px`, falling back to $F_{\text{mid}} \cdot D$).

#### Direction 1: Conversion (`Short Call @ Bid` + `Long Put @ Ask` + `Long Future @ Ask`)
- Upfront option cash flow per unit at $t = 0$: $\text{CF}^{\text{conv}}_0 = C_{\text{bid}} - P_{\text{ask}}$
- Deterministic settlement payoff per unit at $t = T$: $-(S_T - K) + (S_T - F_{\text{ask}}) = K - F_{\text{ask}}$
- Gross Present Value edge per unit:
  $$g_{\text{conv}} = (C_{\text{bid}} - P_{\text{ask}}) - (F_{\text{ask}} - K)\, e^{-rT}$$
- Execution fees per unit:
  $$f_{\text{conv}} = f_{\text{opt}}(S_{\text{ref}}, C_{\text{bid}}) + f_{\text{opt}}(S_{\text{ref}}, P_{\text{ask}}) + \phi_F \cdot F_{\text{ask}}$$
  where $\phi_F$ is the future's taker fee rate (default `0.0005` = 5.0 bps) or maker fee rate when `is_maker=True`.
- Net PV profit USD, notional, and net bps:
  $$\Pi_{\text{conv}} = q \cdot (g_{\text{conv}} - f_{\text{conv}}), \qquad N_{\text{conv}} = q \cdot F_{\text{ask}}, \qquad \text{bps}_{\text{conv}} = 10{,}000 \cdot \frac{\Pi_{\text{conv}}}{N_{\text{conv}}}$$

#### Direction 2: Reversal (`Long Call @ Ask` + `Short Put @ Bid` + `Short Future @ Bid`)
- Upfront option cash flow per unit at $t = 0$: $\text{CF}^{\text{rev}}_0 = P_{\text{bid}} - C_{\text{ask}}$
- Deterministic settlement payoff per unit at $t = T$: $(S_T - K) - (S_T - F_{\text{bid}}) = F_{\text{bid}} - K$
- Gross Present Value edge per unit:
  $$g_{\text{rev}} = (F_{\text{bid}} - K)\, e^{-rT} - (C_{\text{ask}} - P_{\text{bid}})$$
- Execution fees per unit:
  $$f_{\text{rev}} = f_{\text{opt}}(S_{\text{ref}}, C_{\text{ask}}) + f_{\text{opt}}(S_{\text{ref}}, P_{\text{bid}}) + \phi_F \cdot F_{\text{bid}}$$
- Net PV profit USD, notional, and net bps:
  $$\Pi_{\text{rev}} = q \cdot (g_{\text{rev}} - f_{\text{rev}}), \qquad N_{\text{rev}} = q \cdot F_{\text{bid}}, \qquad \text{bps}_{\text{rev}} = 10{,}000 \cdot \frac{\Pi_{\text{rev}}}{N_{\text{rev}}}$$

#### Required Margin & Annualized ROE
For conservative cross-margin deployment (not assuming unverified portfolio margin unless `margin_fraction` is explicitly lowered), required capital for direction $d \in \{\text{conv}, \text{rev}\}$ is:

$$M_d = q \cdot \Bigl(\mu_{\text{margin}} \cdot F_{\text{exec}, d} + \max(0,\; -\text{CF}^d_0) + f_d\Bigr)$$

with default $\mu_{\text{margin}} = 0.15$. Period ROE and annualized ROE are:

$$\text{ROE}_{\text{period}, d} = \frac{\Pi_d}{M_d}, \qquad \text{ROE}_{\text{ann}, d} = \frac{\Pi_d}{M_d \cdot T}$$

#### Execution & Structural Rejections
A direction is rejected (`executable = False`) if any of the following hold:
1. Mismatched underlying, mismatched strike ($|K_C - K_P| > 10^{-9}\max(1, K_C)$), mismatched expiry ($|T_i - T_j| > 10^{-6}$), or $T \le 0$.
2. Crossed or invalid quote ($b < 0$, $a \le 0$, or $b > a$; or future $b \le 0$).
3. Sold option leg has zero executable bid ($C_{\text{bid}} \le 0$ for Conversion; $P_{\text{bid}} \le 0$ for Reversal).
4. Timestamp skew $\max(t_C, t_P, t_F) - \min(t_C, t_P, t_F) > \text{max\_skew\_ms}$, or quote age exceeds `max_age_ms`, or quote timestamp exceeds `now_ms`.
5. Available top-of-book depth across the 3 active sides is below requested `size_contracts`.
6. $\Pi_d \le \text{min\_profit\_usd}$ or $\text{bps}_d < \text{min\_net\_bps}$.

On fair Black-Scholes / Black-76 quotes ($C - P = (F - K)e^{-rT}$), $g_{\text{conv}} \le 0$ and $g_{\text{rev}} \le 0$, so after non-negative fees `executable = False` and reported arb profit is identically `0.0`.

---

### 3.3 Mechanism 1B: Box Spread Implied Financing Rate & Arbitrage (`detect_box_spread_arb`)

Given European call/put pairs at two strikes $0 < K_1 < K_2$ with identical expiry $T > 0$ and spread width $\Delta K = K_2 - K_1 > 0$:

#### Long Box (Synthetic Lending: `+C(K1) - P(K1) - C(K2) + P(K2)`)
- Guaranteed terminal payoff at $T$: $(S_T - K_1) - (S_T - K_2) = \Delta K$.
- Executable gross upfront cost (strictly bid/ask):
  $$B^{\text{long}}_{\text{gross}} = (C_{1,\text{ask}} - P_{1,\text{bid}}) - (C_{2,\text{bid}} - P_{2,\text{ask}})$$
- Total 4-leg capped option fees per unit:
  $$F^{\text{long}}_{\text{box}} = f_{\text{opt}}(S, C_{1,\text{ask}}) + f_{\text{opt}}(S, P_{1,\text{bid}}) + f_{\text{opt}}(S, C_{2,\text{bid}}) + f_{\text{opt}}(S, P_{2,\text{ask}})$$
- All-in capital deployed at $t = 0$: $B^{\text{long}}_{\text{net}} = B^{\text{long}}_{\text{gross}} + F^{\text{long}}_{\text{box}}$.
- Implied continuously compounded lending rate (for $B^{\text{long}}_{\text{net}} > 0$):
  $$r^{\text{long}}_{\text{implied}} = \frac{1}{T} \ln\!\left(\frac{\Delta K}{B^{\text{long}}_{\text{net}}}\right), \qquad r^{\text{long}}_{\text{gross}} = \frac{1}{T} \ln\!\left(\frac{\Delta K}{B^{\text{long}}_{\text{gross}}}\right)$$
- Exact Black-Scholes identity on fair quotes at rate $r$: $B^{\text{long}}_{\text{gross}} = \Delta K\, e^{-rT} \implies r^{\text{long}}_{\text{gross}} = r$.
- Net PV arbitrage profit USD vs cost of capital $r_{\text{cap}}$ (`cost_of_capital_apr`):
  $$\Pi^{\text{long}}_{\text{box}} = q \cdot \left(\Delta K\, e^{-r_{\text{cap}} T} - B^{\text{long}}_{\text{net}}\right)$$
  Positive if and only if $r^{\text{long}}_{\text{implied}} > r_{\text{cap}}$.

#### Short Box (Synthetic Borrowing: `-C(K1) + P(K1) + C(K2) - P(K2)`)
- Guaranteed terminal obligation at $T$: $-\Delta K$.
- Executable gross upfront proceeds (strictly bid/ask):
  $$B^{\text{short}}_{\text{gross}} = (C_{1,\text{bid}} - P_{1,\text{ask}}) - (C_{2,\text{ask}} - P_{2,\text{bid}})$$
- Total 4-leg capped option fees per unit:
  $$F^{\text{short}}_{\text{box}} = f_{\text{opt}}(S, C_{1,\text{bid}}) + f_{\text{opt}}(S, P_{1,\text{ask}}) + f_{\text{opt}}(S, C_{2,\text{ask}}) + f_{\text{opt}}(S, P_{2,\text{bid}})$$
- Net cash raised at $t = 0$: $B^{\text{short}}_{\text{net}} = B^{\text{short}}_{\text{gross}} - F^{\text{short}}_{\text{box}}$.
- Implied continuously compounded borrow rate (for $B^{\text{short}}_{\text{net}} > 0$):
  $$r^{\text{short}}_{\text{implied}} = \frac{1}{T} \ln\!\left(\frac{\Delta K}{B^{\text{short}}_{\text{net}}}\right)$$
- Net PV arbitrage profit USD vs funding/deployment rate $r_{\text{cap}}$:
  $$\Pi^{\text{short}}_{\text{box}} = q \cdot \left(B^{\text{short}}_{\text{net}} - \Delta K\, e^{-r_{\text{cap}} T}\right)$$
  Positive if and only if $r^{\text{short}}_{\text{implied}} < r_{\text{cap}}$ (cheaper synthetic borrowing than external funding cost).

---

### 3.4 Mechanism 2: Multi-Hop Finite-Depth L2 Triangular & Cross-Stablecoin Arbitrage (`walk_triangular_cycle_l2`)

Consider a directed closed currency cycle of $M \ge 2$ legs $A_0 \to A_1 \to \dots \to A_M = A_0$ (e.g., `USDC -> BTC -> ETH -> USDC` or `USDT -> SOL -> USDC -> USDT`). Each leg $k \in \{0, \dots, M-1\}$ executes on a discrete L2 orderbook with sorted levels `bids` (descending) and `asks` (ascending), per-leg fee $f_k = \text{fee\_bps}_k \times 10^{-4}$, optional tick size $\tau_k \ge 0$, and optional base lot step $\delta_k \ge 0$.

#### Conservative Tick & Lot Quantization
- If $\tau_k > 0$: ask prices round **up** to $\lceil p / \tau_k \rceil \tau_k$; bid prices round **down** to $\lfloor p / \tau_k \rfloor \tau_k$.
- **Buy hop (`side = "buy"`, `in_asset = quote`, `out_asset = base`):** walks asks in ascending price order consuming quote input $x_k$:
  - Fills base quantity $b_{\text{raw}}$ across levels until $x_k$ is exhausted (or rejects `"unfilled_hop"` if total ask quote value $< x_k$).
  - If $\delta_k > 0$, truncates base filled **down** to $b_k = \lfloor b_{\text{raw}} / \delta_k \rfloor \delta_k$ and re-computes exact spent quote $x_k^{\text{used}} \le x_k$ across the ask levels. Any unspent intermediate dust on hops $k \ge 1$ is conservatively valued at `0` (stranded dust never inflates profit).
  - Net base delivered to hop $k+1$: $x_{k+1} = b_k (1 - f_k)$.
- **Sell hop (`side = "sell"`, `in_asset = base`, `out_asset = quote`):** walks bids in descending price order selling base input $x_k$:
  - If $\delta_k > 0$, truncates base sold **down** to $b_k = \lfloor x_k / \delta_k \rfloor \delta_k$.
  - Fills across bids until $b_k$ is exhausted (or rejects `"unfilled_hop"` if total bid base depth $< b_k$), generating gross quote $Q_k$.
  - Net quote delivered to hop $k+1$: $x_{k+1} = Q_k (1 - f_k)$.

#### Non-Atomic Leg-Drop & Reverse-L2 Unwind Risk Deduction
Because sequential CEX spot legs are non-atomic, suppose each downstream leg $j \in \{1, \dots, M-1\}$ fails/drops independently with probability $p = \text{leg\_drop\_prob} \in [0, 1]$ (if leg $0$ fails IOC, no inventory is acquired).
- Probability all $M$ legs complete cleanly: $P_{\text{complete}} = (1 - p)^{M-1}$.
- Probability leg $j \ge 1$ is the **first** leg to drop: $P_{\text{drop}, j} = (1 - p)^{j-1} p$.
- If leg $j$ drops while holding $x_j$ of intermediate currency $A_j$, we simulate unwinding $x_j$ backward along $A_j \to A_{j-1} \to \dots \to A_0$ by walking the **opposite side** of the live L2 books (bids for prior buys, asks for prior sells), paying reverse-path leg fees plus an adverse-selection shock $\alpha_{\text{adv}}$ (`adverse_unwind_bps`, default `5.0` bps per dropped leg) to recover $u_j(x_0)$ of $A_0$ (with conservative fallback penalty if the opposite side lacks depth).
- Realized unwind loss on drop at leg $j$: $L_j(x_0) = \max\!\bigl(0,\; x_0^{\text{used}} - u_j(x_0)\bigr)$.
- Expected unwind cost and expected net profit in units of $A_0$:
  $$\mathbb{E}[L_{\text{unwind}}(x_0)] = \sum_{j=1}^{M-1} (1 - p)^{j-1} p \cdot L_j(x_0)$$
  $$\Pi_{\text{complete}}(x_0) = x_M(x_0) - x_0^{\text{used}}$$
  $$\Pi_{\text{expected}}(x_0) = (1 - p)^{M-1} \cdot \Pi_{\text{complete}}(x_0) - \mathbb{E}[L_{\text{unwind}}(x_0)]$$
  Execution requires BOTH $\Pi_{\text{complete}}(x_0) > 0$ AND $\Pi_{\text{expected}}(x_0) > 0$.

#### Concave Depth Size Optimization (Breakpoint Scan + Golden-Section Refinement)
1. **Exact backward capacity propagation:** Compute the exact maximum starting amount $X_{\text{cap}}$ that fills all $M$ hops without exhausting any leg's L2 depth by inverting each leg backward from $M-1$ to $0$.
2. **Exact level breakpoints:** Map every cumulative depth kink of every forward leg (and reverse unwind book) back to $A_0$, intersected with $(0, U]$ where $U = \min(\text{start\_amount}, X_{\text{cap}})$.
3. **Breakpoint scan + golden-section search:** On piecewise-linear continuous books, $\Pi_{\text{expected}}(x_0)$ is concave piecewise-linear so its exact global maximum lies at a breakpoint. Evaluating all candidate breakpoints locates the exact peak bracket $[a, b]$, and golden-section refinement on adjacent intervals resolves any interior optimum induced by lot-size discretization or unwind curvature.

---

### 3.5 Causal Stream Simulation & Anti-Double-Counting Protocol (`simulate_parity_stream_causal`)

Processing a chronological stream of frames `frames = [f_0, f_1, ..., f_{N-1}]`:
1. **Monotonic clock check:** Reject any frame with `f_t.timestamp_ms < last_stream_ts` as `"out_of_order"` without sorting ahead.
2. **Per-leg causality & freshness:** Reject any quote with `quote_ts > frame_ts` (`"future_quote"`), `frame_ts - min(quote_ts) > max_quote_age_ms` (`"stale_quote"`), or `max(quote_ts) - min(quote_ts) > max_skew_ms` (`"timestamp_skew_exceeded"`).
3. **Anti-double-counting state fingerprint:** For each opportunity slot (`slot_key`), build a canonical immutable fingerprint of executable bid/ask prices and sizes across all legs (independent of outer polling timestamp). Once a trade executes on state fingerprint $S^*$, subsequent consecutive frames presenting the identical quote state $S^*$ (or identical already-traded non-zero quote timestamps) are skipped as `"unchanged_state"` until the market state genuinely transitions away from $S^*$.
4. **Optional cooldown & cost-multiplier stress:** Supports per-slot `cooldown_ms` and `cost_multiplier` (e.g., `2.0` for `GROUND_TRUTH.md §5` double-cost stress testing).

---

## 4. Honest Failure Modes

1. **Non-Atomic Leg-Drop & Adverse Selection (Both Mechanisms):**
   Neither multi-leg CEX options+futures orders (unless executed via an exchange-native combo/RFQ book with wider spreads) nor multi-hop spot triangular orders execute atomically. If a competing HFT snipes the thin option leg or intermediate cross pair 2 ms before our IOC arrives, we hold naked delta/gamma (in parity/box) or unhedged altcoin inventory (in triangular) and must cross widened spreads to flatten. Our `leg_drop_prob` unwind model captures average severity, but fat-tailed flash-crash gaps can exceed `adverse_unwind_bps`.
2. **Deribit Inverse (Coin-Margined) Collateral Convexity:**
   Standard Deribit BTC/ETH options and quarterly futures are inverse coin-margined (settled in BTC/ETH). Under coin margin, a 3-leg Conversion/Reversal or 4-leg Box Spread denominated in USD can suffer BTC-denominated mark-to-market collateral mismatches during large spot moves unless linear USDC-settled contracts are used or residual coin-delta from USD cash flows is explicitly hedged.
3. **Delivery / Settlement Fees, Pin Risk & Early Assignment Boundaries:**
   While Deribit, OKX, Bybit, and Binance crypto options are European-settled (eliminating American early exercise), exchanges charge settlement/delivery fees on ITM expiry (e.g., Deribit delivery fee on options, capped at 12.5% of intrinsic) and compute settlement price over a 30-minute TWAP window. If the options and quarterly future have any index-reference mismatch or differing delivery fee schedule, expiry PnL can leak several bps.
4. **Margin Lockup, Funding Drift & Liquidation During Convergence:**
   A Conversion, Reversal, or Box Spread locks capital until expiry $T$ (often 30–180 days) unless closed early at a tighter spread. If one leg experiences huge mark-to-market unrealized loss before expiry while the offsetting leg's profit sits on a separate venue or isolated margin bucket, cross-venue margin calls can force premature liquidation at a loss before guaranteed parity convergence at $T$.
5. **Feed Latency, Clock Skew & Unverified Fee Tiers:**
   Cross-exchange or cross-engine timestamps (options engine vs futures engine vs spot matching engine) can drift by tens to hundreds of milliseconds during volatility spikes. Furthermore, base fee tiers in `apex/venue_profiles.py` are unverified; volume-tier rebates (VIP maker) dramatically change profitability thresholds and must be verified per account.
6. **Stablecoin Depeg Tail Risk (Cross-Stablecoin Cycles):**
   A `USDT -> SOL -> USDC -> USDT` cycle looks risk-free only if the final `USDC -> USDT` leg executes before the stablecoin peg moves further. During a real depeg event (e.g., USDC March 2023), leg-drop probability surges far above `0.02`, converting a 5 bp arb attempt into a 500 bp directional stablecoin exposure.

---

## 5. Pre-Registration Controls, Validation Gates & Kill Criteria (`GROUND_TRUTH.md` §5, §6)

### 5.1 Mandatory Controls
1. **Bit-for-Bit Lookahead Shuffling Invariance (`GROUND_TRUTH.md §0.2, §6.5`):** Scrambling, mutating, or reordering all stream frames strictly after cutoff $t_0$ must leave every decision, trade, rejection, and cumulative PnL at $\le t_0$ bit-for-bit identical.
2. **Fair-Quote & Shuffled-Leg Null Control:**
   - Exact Black-Scholes / Black-76 fair quotes must yield **0 executable trades and 0.0 USD arb profit** for both Put-Call-Forward Parity and Box Spreads.
   - Randomly shuffling legs across non-matching timestamps/strikes or pricing flat balanced books must yield $\le 0$ net PnL after realistic fees and unwind deduction.
3. **Mid-Price Hallucination Control:** Synthetic cycles with positive mid-to-mid return but negative bid/ask L2 walk must be strictly rejected (`executable = False`).
4. **Double-Cost (`cost_multiplier = 2.0`) & Elevated Leg-Drop Stress (`leg_drop_prob = 0.05`):** Any real-data candidate must remain net positive under doubled fees and elevated leg-drop unwind rates.

### 5.2 Data Splits & Promotion Bar (For Future Real-Data Study)
- Requires synchronized tick/L2 capture (Deribit options + quarterly futures BBO/L2 tape; Binance/OKX/Bybit/HL spot L2 tape with synchronized exchange + receive timestamps).
- **Development / Holdout:** Chronological 70% / 30% split with locked single-use holdout opened at most once via `apex.validation.holdout.open_once`.
- **Pass Bar (`GROUND_TRUTH.md §5`):** Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ at live firm `REGISTRY_TRIALS`, bootstrap 95th-percentile max drawdown $< 25\%$, $\ge 100$ deduplicated trades, positive net PnL at `2x` fees and elevated `leg_drop_prob`, and positive annualized ROE net of funding cost on locked margin.
- **Immediate Kill Criteria (retire without tuning):**
  1. Any violation of lookahead invariance or non-zero profit on fair Black-Scholes quotes.
  2. Double-counting of unchanged resting quotes inflating trade counts.
  3. Negative expected net PnL at `2x` fee stress or `leg_drop_prob = 0.05`.
  4. Holdout failure (logged honestly as `FAILS HOLDOUT`; zero post-hoc threshold fitting).
- **Registration & Capital Boundary:** Two proposed trial clusters (`synthetic_parity_options_arb` and `triangular_l2_arb`) to be merged into `docs/HL_EDGE.md` ONLY by the main agent. Passing offline or real-data gates earns **only** a forward shadow/paper run, never live capital or order routing without explicit owner authorization.
