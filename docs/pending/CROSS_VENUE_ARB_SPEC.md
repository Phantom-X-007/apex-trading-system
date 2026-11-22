# Cross-Venue Arbitrage & Multi-Venue Smart Order Router — Mathematical Specification

**Status:** DRAFT pre-registration specification only. **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged; zero runs on live or archival market data; zero live order paths (`order_path == "none"` on all non-Hyperliquid venues per `apex/venue_profiles.py`).

- **Implementation target:** [`apex/strategies/cross_venue_arb.py`](../../apex/strategies/cross_venue_arb.py) (pure causal Python: stdlib + `numpy`/`pandas` + read-only imports from `apex/venue_profiles.py` and `apex/adl.py`).
- **Verification suite:** [`tests/test_cross_venue_arb.py`](../../tests/test_cross_venue_arb.py).

---

## 0. Ground-Truth Venue & Accounting Contracts

Every constant and sign convention below is inherited directly from `docs/GROUND_TRUTH.md` (§1.1–§1.2, §5–§6), `apex/venue_profiles.py`, and `apex/adl.py`.

| Venue (`venue_profiles.py`) | Default Interval $h_v$ | Anchor UTC | Base Taker / Maker (bp) | Contract Unit | Margin Asset | Carry Kind | Verified Fields | `order_path` |
|---|---:|---:|---:|---|---|---|---|---|
| `hyperliquid` | 1 h | 00:00 | 4.5 / 1.5 | `coin` | USDC | discrete | none (base tier unverified) | `live` (disarmed pilot) |
| `binance` | 8 h (some 4 h / 1 h) | 00, 08, 16 | 5.0 / 2.0 | `coin` | USDT | discrete | `interval_h`, `anchor_h` (`BINANCE_FAQ`) | `none` |
| `okx` | 8 h (confirm/inst) | 00, 08, 16 | 5.0 / 2.0 | `contract_ctVal` | USDT | discrete | none (DNS failures 2026-11-19) | `none` |
| `bybit` | 8 h (some shorter) | 00, 08, 16 | 5.5 / 2.0 | `coin` | USDT | discrete | none | `none` |
| `deribit` | 8 h ref (continuous) | 08:00 settle | 3.5 / 1.5 | `inverse_usd` | BTC/ETH | continuous | `taker_bp`, `maker_bp`, `carry` (Audit V09) | `none` |

**Mandatory conventions:**
1. **Funding sign convention:** Published rate $r_v$ is per settlement interval $h_v$. When $r_v > 0$, **longs pay** $r_v \times \text{notional}$ and **shorts receive** $r_v \times \text{notional}$.
2. **Closed-bar UTC causality:** Every bar is labelled by its naive UTC open timestamp $t$ and closes at $t + \Delta t$. Decisions at bar $t$ use strictly data with close $\le t + \Delta t$; held positions earn bar $t+1$ funding and return (`w.shift(1)`).
3. **Zero mid fills:** Every book-based trade walks real L2 bid/ask quantities level-by-level. Mid prices are retained strictly as diagnostic metadata, never as fill prices.
4. **Unverified venue parameters:** Any fee or clock listed by `venue_profiles.unverified(name)` must be confirmed against the live account schedule (and per-symbol funding interval endpoints such as Binance `GET /fapi/v1/fundingInfo`) before any paper-to-live promotion.

---

## 1. Cross-Venue Perpetual Funding Arbitrage

### 1.1 Strict Venue-Clock Annualisation

Funding rates on different venues are denominated on different settlement clocks (e.g., Hyperliquid 1 h vs Binance/OKX/Bybit 8 h; Binance dynamically shifts capped/floored symbols to 4 h or 1 h per `BINANCE_2025`). Comparing raw per-interval rates across venues is a structural bug (an 8× magnitude error between 1 h and 8 h clocks).

For venue $v$ (or symbol-specific override $(v, c)$) with settlement interval $h_v \in \mathbb{Z}_{>0}$ satisfying $24 \bmod h_v = 0$, the simple annualised funding rate (365-day year, identical to `apex.venue_profiles.annualised`) is:

$$A_v(r_v, h_v) = r_v \cdot \frac{24}{h_v} \cdot 365.$$

Example parity check:
- $r_{\text{HL}} = +0.0001$ ($1\text{ bp/h}$ on $h=1$) $\implies A_{\text{HL}} = +0.8760$ ($+87.60\%/\text{yr}$).
- $r_{\text{BN}} = +0.0008$ ($8\text{ bp/8h}$ on $h=8$) $\implies A_{\text{BN}} = +0.8760$ ($+87.60\%/\text{yr}$).
- Gross spread $A_{\text{HL}} - A_{\text{BN}} = 0.0$, whereas a raw-rate comparison would falsely claim a $7\text{ bp}$ spread in the wrong direction.

### 1.2 Pair Economics: Short Venue $S$, Long Venue $L$

Consider a delta-neutral hedged pair holding $\$1$ notional **short** on venue $S$ and $\$1$ notional **long** on venue $L$ ($S \neq L$) over expected holding horizon $H > 0$ days:

1. **Gross annualised funding spread:**
   $$G_{\text{ann}}(S, L) = A_S(r_S, h_S) - A_L(r_L, h_L).$$
   Matches `apex.venue_profiles.funding_gap(r_S, h_S, r_L, h_L)`: positive means shorting $S$ and longing $L$ collects net funding.

2. **2× Round-trip execution cost (both legs, open + close = 4 taker crosses):**
   Let $\tau_v \ge 0$ be venue $v$'s per-side taker fee (bp) and $\sigma_v \ge 0$ be per-side slippage/spread (bp; default $2.0\text{ bp}$ top-liquidity baseline when not derived from live L2 walk). Opening and closing both legs incurs:
   $$C_{\text{rt,bp}}(S, L) = 2(\tau_S + \sigma_S) + 2(\tau_L + \sigma_L).$$
   Amortised over holding horizon $H$ days:
   $$C_{\text{exec,ann}}(S, L; H) = \frac{C_{\text{rt,bp}}(S, L) \times 10^{-4}}{H} \cdot 365.$$

3. **Cross-venue margin / borrow drag:**
   Because collateral posted on venue $S$ cannot cross-margin venue $L$, holding $\$1$ notional on each leg with per-leg margin fraction $m \ge 0$ ties up $K = 2m$ dollars of equity per $\$1$ leg notional (default $m = 0.5$, i.e. 2× per-leg leverage $\implies K = 1.0$). At annualised capital/borrow rate $r_{\text{borrow}} \ge 0$:
   $$D_{\text{borrow}} = (2m) \cdot r_{\text{borrow}}.$$

4. **Verified ADL priority check and penalty (`apex/adl.py`):**
   Using Hyperliquid's verified sorting index (`apex/adl.py`, `ADL_FORMULA_VERIFIED = "2026-11-22"`):
   $$s_v = \begin{cases} g_v \cdot \dfrac{N_v}{E_v}, & \text{if } \text{uPnL}_v > 0 \text{ and } E_v > 0, \\ 0, & \text{otherwise,} \end{cases} \qquad g_v = \begin{cases} \text{mark}/\text{entry}, & \text{long}, \\ \text{entry}/\text{mark}, & \text{short}, \end{cases}$$
   with bands via `apex.adl.band_of(s_v)`:
   - `low`: $s_v < \text{ADL\_WATCH}$ ($1.5$) $\implies \text{penalty}_v = 0$.
   - `WATCH`: $\text{ADL\_WATCH} \le s_v < \text{ADL\_HIGH}$ ($3.0$) $\implies$ linear annualised drag:
     $$P_{\text{adl}, v} = \lambda_{\text{watch}} \cdot \left(0.5 + 0.5 \cdot \frac{s_v - \text{ADL\_WATCH}}{\text{ADL\_HIGH} - \text{ADL\_WATCH}}\right), \qquad \lambda_{\text{watch}} = 0.05\text{ (default }5\%/\text{yr)}.$$
   - `HIGH`: $s_v \ge \text{ADL\_HIGH}$ ($3.0$) $\implies$ **HARD REJECT** on the entire pair if *either* leg ($S$ or $L$) is `HIGH`. A profitable leg auto-deleveraged at previous mark price destroys the hedge instantaneously.

   Total ADL penalty: $P_{\text{adl}}(S, L) = P_{\text{adl}, S} + P_{\text{adl}, L}$.

5. **Net steady-state carry, net annualised edge, and breakeven horizon:**
   $$N_{\text{carry,ann}}(S, L) = G_{\text{ann}}(S, L) - D_{\text{borrow}} - P_{\text{adl}}(S, L),$$
   $$E_{\text{net,ann}}(S, L; H) = N_{\text{carry,ann}}(S, L) - C_{\text{exec,ann}}(S, L; H),$$
   $$T_{\text{be}}(S, L) = \begin{cases} \dfrac{365 \cdot C_{\text{rt,bp}}(S, L) \times 10^{-4}}{N_{\text{carry,ann}}(S, L)}, & N_{\text{carry,ann}}(S, L) > 0, \\[8pt] +\infty, & N_{\text{carry,ann}}(S, L) \le 0. \end{cases}$$

6. **Strict acceptance gate & ranking:**
   A candidate pair $(S, L)$ is accepted **if and only if**:
   $$\text{band}(s_S) \neq \texttt{"HIGH"} \;\land\; \text{band}(s_L) \neq \texttt{"HIGH"} \;\land\; E_{\text{net,ann}}(S, L; H) > 0.$$
   (Note: $E_{\text{net,ann}} > 0 \iff N_{\text{carry,ann}} > 0 \land T_{\text{be}} < H$.) Accepted pairs are ranked strictly descending by $E_{\text{net,ann}}$, with deterministic tie-breaks $(C_{\text{rt,bp}}, S, L)$.

### 1.3 Causal Panel Signal Generator with Hysteresis

For each coin $c$ across venues $\mathcal{V}$ over sorted closed bars $t = 0, \dots, T-1$:
1. Convert each venue's funding frame via $A_{v,c,t} = r_{v,c,t} \cdot (24 / h_{v,c}) \cdot 365$, apply strictly causal rolling mean $\bar{A}_{v,c,t} = \text{mean}(A_{v,c,t-W+1..t})$ ($W = \text{lookback\_bars} \ge 1$), and optional `signal_lag` shift.
2. Eligible venues $\mathcal{V}_{\text{elig}}(c, t)$: finite $\bar{A}_{v,c,t}$ and (if ADL series supplied) $\text{band}(\text{adl}_{v,c,t}) \neq \texttt{"HIGH"}$.
3. Entry/exit hysteresis with parameters $\theta_{\text{exit}} \le \theta_{\text{entry}}$ and amortised round-trip cost $H_{\text{cost}}(S, L) = (C_{\text{rt,bp}}(S, L) \cdot 10^{-4} / H) \cdot 365$:
   - Define entry net spread $N^{\text{entry}}_t(S, L) = \bar{A}_{S,c,t} - \bar{A}_{L,c,t} - r_{\text{borrow}} - H_{\text{cost}}(S, L)$ and ongoing hold spread $N^{\text{hold}}_t(S, L) = \bar{A}_{S,c,t} - \bar{A}_{L,c,t} - r_{\text{borrow}}$.
   - **If flat at $t-1$:** Enter best eligible pair $(S^*, L^*)$ maximising $N^{\text{entry}}_t(S, L)$ iff $N^{\text{entry}}_t(S^*, L^*) > \max(\theta_{\text{entry}}, 0)$.
   - **If holding $(S_{\text{prev}}, L_{\text{prev}})$ at $t-1$:**
     - If $S_{\text{prev}} \notin \mathcal{V}_{\text{elig}}(c, t)$ or $L_{\text{prev}} \notin \mathcal{V}_{\text{elig}}(c, t)$: exit immediately to flat.
     - Else if $N^{\text{hold}}_t(S_{\text{prev}}, L_{\text{prev}}) < \theta_{\text{exit}}$: exit to flat (and enter $(S^*, L^*)$ iff it satisfies the flat-entry condition above).
     - Else if a distinct eligible pair $(S^*, L^*)$ improves over ongoing carry net of switching cost by more than the entry hurdle:
       $$N^{\text{entry}}_t(S^*, L^*) - N^{\text{hold}}_t(S_{\text{prev}}, L_{\text{prev}}) > \max(\theta_{\text{entry}}, 0),$$
       rotate to $(S^*, L^*)$; otherwise hold $(S_{\text{prev}}, L_{\text{prev}})$.
4. Output target weight panel $W_t(v, c) \in \{-w_{\max}, 0, +w_{\max}\}$ with exact per-coin dollar neutrality $\sum_{v \in \mathcal{V}} W_t(v, c) = 0$ at every bar $t$. Realized PnL uses `held = W.shift(1)` (strictly closed-bar causal).

---

## 2. Cross-Venue Basis / Spot-Perp Executable-Book Arbitrage

### 2.1 Synchronous L2 Depth Walk (Zero Mid Fills)

To evaluate buying on `buy_book` (asks sorted ascending: $(a_1, q^a_1), \dots, (a_m, q^a_m)$) and simultaneously selling the **exact same base quantity** on `sell_book` (bids sorted descending: $(b_1, q^b_1), \dots, (b_n, q^b_n)$) up to buy-notional budget $B = \text{size\_usd} > 0$:

Maintain pointers $(i, j)$ with remaining level quantities $(\tilde{q}^a_i, \tilde{q}^b_j)$ and remaining USD budget $\tilde{B}$ (initially $B$). At each step while $i \le m$, $j \le n$, and $\tilde{B} > 0$:

$$dq = \min\!\left(\tilde{q}^a_i,\; \tilde{q}^b_j,\; \frac{\tilde{B}}{a_i}\right),$$
$$Q \leftarrow Q + dq, \qquad N_{\text{buy}} \leftarrow N_{\text{buy}} + a_i \cdot dq, \qquad N_{\text{sell}} \leftarrow N_{\text{sell}} + b_j \cdot dq, \qquad \tilde{B} \leftarrow \max(0, \tilde{B} - a_i \cdot dq).$$

Advance $i$ when $\tilde{q}^a_i$ is exhausted and $j$ when $\tilde{q}^b_j$ is exhausted.

Exact outputs:
- Unfilled remainder: $U_{\text{usd}} = \max(0, B - N_{\text{buy}})$, fill ratio $\rho = N_{\text{buy}} / B \in [0, 1]$.
- Executable VWAPs (undefined / `NaN` when $Q = 0$):
  $$\text{VWAP}_{\text{buy}} = \frac{N_{\text{buy}}}{Q}, \qquad \text{VWAP}_{\text{sell}} = \frac{N_{\text{sell}}}{Q}.$$
- Gross executable basis (bp):
  $$G_{\text{bp}} = \frac{\text{VWAP}_{\text{sell}} - \text{VWAP}_{\text{buy}}}{\text{VWAP}_{\text{buy}}} \times 10^4.$$

### 2.2 Exact Fee & Transfer/Settlement Latency Penalty

Let $f_{\text{buy}} = \text{buy\_fee\_bp} \times 10^{-4}$, $f_{\text{sell}} = \text{sell\_fee\_bp} \times 10^{-4}$, and $p_{\text{xfer}} = \text{transfer\_penalty\_bp} \times 10^{-4} \ge 0$ capture settlement/transfer latency costs (on-chain bridge + gas + inventory drift risk over transfer time $\tau_{\text{settle}}$ + funding/borrow drag during settlement):

$$\Pi_{\text{net}} = N_{\text{sell}}(1 - f_{\text{sell}}) - N_{\text{buy}}(1 + f_{\text{buy}} + p_{\text{xfer}}),$$
$$\text{net\_bps} = \frac{\Pi_{\text{net}}}{N_{\text{buy}}} \times 10^4 = \left(\frac{\text{VWAP}_{\text{sell}}(1 - f_{\text{sell}})}{\text{VWAP}_{\text{buy}}} - (1 + f_{\text{buy}} + p_{\text{xfer}})\right) \times 10^4.$$

Total cost in basis points of buy notional:
$$C_{\text{total,bp}} = \text{buy\_fee\_bp} + \text{sell\_fee\_bp} \cdot \frac{\text{VWAP}_{\text{sell}}}{\text{VWAP}_{\text{buy}}} + \text{transfer\_penalty\_bp}, \qquad \text{net\_bps} = G_{\text{bp}} - C_{\text{total,bp}}.$$

The arbitrage is **executable** iff $Q > 0$ and $\text{net\_bps} > 0$. Additionally, the evaluator reports `max_profitable_buy_usd`: the maximum matched buy notional over the full order books for which each marginal slice $(a_i, b_j)$ satisfies $b_j(1 - f_{\text{sell}}) > a_i(1 + f_{\text{buy}} + p_{\text{xfer}})$.

---

## 3. Multi-Venue Convex / Greedy L2 Smart Order Router (SOR)

### 3.1 Optimization Problem

Given parent order side $\in \{\texttt{"buy"}, \texttt{"sell"}\}$, target base quantity $Q_{\text{target}} > 0$, venues $i \in \{1, \dots, M\}$ with L2 books, taker fees $f_i = \text{fee\_bp}_i \times 10^{-4} \in [0, 1)$, and per-venue quantity/margin caps $c_i \in [0, \infty]$:

Let venue $i$'s relevant side have sorted price-quantity levels $\{(p_{i,k}, s_{i,k})\}_{k=1}^{K_i}$ (asks ascending for buy; bids descending for sell), total depth $D_i = \sum_k s_{i,k}$, and effective upper bound $u_i = \min(c_i, D_i)$. The maximum executable quantity is:

$$Q_{\text{exec}} = \min\!\left(Q_{\text{target}},\; \sum_{i=1}^M u_i\right).$$

Define venue $i$'s piecewise-linear cumulative all-in cost (buy) or net proceeds (sell):
- **Buy:** $C_i(q_i) = \int_0^{q_i} p_i^{\text{ask}}(x)(1 + f_i)\,dx$, minimizing:
  $$\min_{0 \le q_i \le u_i,\;\sum_i q_i = Q_{\text{exec}}} \sum_{i=1}^M C_i(q_i) = p_{\text{ref}} Q_{\text{exec}} + \min \sum_{i=1}^M \Big(\underbrace{(\text{vwap}_i(q_i) - p_{\text{ref}}) q_i}_{\text{vwap\_impact}_i(q_i)} + \underbrace{f_i \cdot \text{vwap}_i(q_i) \cdot q_i}_{\text{taker\_fee}_i(q_i)}\Big).$$
- **Sell:** $R_i(q_i) = \int_0^{q_i} p_i^{\text{bid}}(x)(1 - f_i)\,dx$, minimizing execution shortfall (equivalently maximizing $\sum_i R_i(q_i)$):
  $$\min_{0 \le q_i \le u_i,\;\sum_i q_i = Q_{\text{exec}}} \sum_{i=1}^M \Big(\underbrace{(p_{\text{ref}} - \text{vwap}_i(q_i)) q_i}_{\text{vwap\_impact}_i(q_i)} + \underbrace{f_i \cdot \text{vwap}_i(q_i) \cdot q_i}_{\text{taker\_fee}_i(q_i)}\Big).$$

### 3.2 Proof of Global Optimality of Effective-Price Greedy Slicing

For each venue $i$, $p_i^{\text{ask}}(x)$ is non-decreasing and $1 + f_i > 0$, so $C'_i(q_i) = p_i^{\text{ask}}(q_i)(1 + f_i)$ is non-decreasing and $C_i(q_i)$ is **convex**. Symmetrically for sells, $-R'_i(q_i) = -p_i^{\text{bid}}(q_i)(1 - f_i)$ is non-decreasing, so $-R_i(q_i)$ is **convex**.

By KKT optimality for separable convex minimization over the bounded simplex $\{q \in \mathbb{R}^M : \sum_i q_i = Q_{\text{exec}},\; 0 \le q_i \le u_i\}$, an allocation $q^*$ is globally optimal iff there exists $\lambda^* \in \mathbb{R}$ such that for every venue $i$:
- $q_i^* < u_i \implies C'_i(q_i^{*+}) \ge \lambda^*$, and
- $q_i^* > 0 \implies C'_i(q_i^{*-}) \le \lambda^*$.

Sorting all individual L2 slices $(i, k)$ globally by effective marginal price:
- **Buy:** $p^{\text{eff}}_{i,k} = p_{i,k}(1 + f_i)$ ascending, tie-broken deterministically by $(p^{\text{eff}}_{i,k}, \text{fee\_bp}_i, \text{venue}_i, k)$,
- **Sell:** $p^{\text{eff}}_{i,k} = p_{i,k}(1 - f_i)$ descending, tie-broken deterministically by $(-p^{\text{eff}}_{i,k}, \text{fee\_bp}_i, \text{venue}_i, k)$,

and filling each slice up to $\min(\text{rem\_target}, s_{i,k}, \text{rem\_cap}_i)$ guarantees every filled unit has marginal cost $\le \lambda^*$ and every unfilled uncapped unit has marginal cost $\ge \lambda^*$, hence achieves the **exact global minimum**.

**Corollary (Single-Venue Dominance):** For any single venue $v$ capable of filling $Q_{\text{exec}}$ within its cap ($u_v \ge Q_{\text{exec}}$), the single-venue plan $q^{(v)} = Q_{\text{exec}} e_v$ is feasible; therefore the router's all-in price is **strictly better than or equal to** the best feasible single venue.

**Static SOR Scope Boundary:** This router solves the exact instantaneous L2 split. Live multi-venue dispatch additionally requires lot/tick rounding (`price_to_precision` / `amount_to_precision`), $10 minimum notional checks, IOC/fill-or-kill leg coordination, and latency-adjusted stale-quote filtering (`MAX_BBO_AGE_MS`).

---

## 4. Honest Failure Modes & Structural Risks

1. **Liquidation asymmetry across isolated & cross-margin venues:**
   - Winning unrealized PnL on Venue A cannot collateralize the losing leg on Venue B. A rapid 25–40% move liquidates the losing leg on Venue B (even while combined portfolio PnL is near zero), leaving a naked directional position on Venue A.
   - Isolated-only builder markets (`noCross` / `strictIsolated` in `GROUND_TRUTH.md` §1.1, §3) cannot share margin even within Hyperliquid.
   - Inverse coin-margined contracts (Deribit BTC/ETH) have nonlinear USD delta and collateral value that moves with spot, creating convexity mismatch against linear USDC/USDT perps.

2. **Funding interval & settlement clock mismatch:**
   - Hyperliquid settles every 1 h while Binance/OKX/Bybit default to 8 h (00:00, 08:00, 16:00 UTC). Between two 8 h settlements, 7 hourly Hyperliquid payments occur and can flip sign before the 8 h leg collects/pays.
   - Binance switches symbols hitting funding caps/floors from 8 h to 4 h or 1 h (`BINANCE_2025`); stale interval metadata corrupts annualisation by 2×–8×.
   - Perp basis frequently snaps around 8 h funding timestamps, erasing collected funding if entry/exit straddles settlement.

3. **Collateral transfer & rebalancing lag:**
   - Moving USDC/USDT between venues takes minutes to hours (chain congestion, CEX withdrawal batching, manual compliance holds). Capital in transit counts as neither venue's margin, creating margin crunch during volatility spikes.
   - Stablecoin basis risk: Hyperliquid settles in USDC while Binance/OKX/Bybit USD-M settle in USDT. A 30–100 bp USDT/USDC depeg creates unhedged quote-currency PnL larger than weeks of carry.

4. **Venue halt, withdrawal freeze & operational failure:**
   - Scheduled or emergency exchange maintenance, matching-engine halts, withdrawal freezes, API rate-limit bans (Binance 429 $\to$ 418 IP ban; Deribit 10028 session termination), and regional DNS/network failures (OKX DNS failures recorded 2026-11-19 in `venue_profiles.py`) can trap one leg open while the other is closed.

5. **Auto-deleveraging (ADL) hedge breakage:**
   - During extreme liquidation cascades exceeding insurance funds / HLP vault capacity, profitable legs are forcibly closed at previous mark price (`apex/adl.py`). The remaining losing leg becomes instantaneously unhedged at peak volatility.

6. **Phantom/stale L2 liquidity & partial-fill leg risk:**
   - Simultaneous market-maker quote pulls across venues mean observed L2 snapshots can evaporate during network transit (20–200 ms), turning apparent positive basis arb into a partial fill (`iocCancelRejected`, `marketOrderNoLiquidityRejected`) with adverse-selection loss on the filled leg.

---

## 5. Pre-Registration Controls, Research Gates & Kill Criteria

Per `docs/GROUND_TRUTH.md` §5–§6, **before** any real historical backtest or shadow paper deployment:

### 5.1 Registration & Holdout Discipline
- Merge registration into `docs/HL_EDGE.md` and increment `apex/trials.py:REGISTRY_TRIALS` (currently `320`) by 1 cluster before touching archival multi-venue funding/L2 data.
- Seal the holdout period behind `apex.strategies.HoldoutGuard` (single-use write-before-read guard); never open holdout unless every development gate passes.

### 5.2 Mandatory Validation & Controls
1. **Lookahead-shuffling invariance:**
   - Future-perturbation test: mutating or truncating bars strictly after $t$ changes zero signal values at $\le t$ (bit-for-bit exact).
   - Shuffled-label control: randomly permuting forward funding realization labels across time (50+ deterministic seeds) must collapse net edge to $\le 0$ (mean Sharpe near $0$); real signal must beat control by $\ge +2.0\text{ sd}$.
2. **Execution cost & latency stress:**
   - Base costs use verified/conservative venue taker fees + L2 walk slippage + borrow drag + transfer penalty.
   - Double-cost stress (`2.0x` taker + slippage) must remain net Sharpe $> 0$.
   - Latency stress (`signal_lag = 1` bar late) must remain net Sharpe $> 0$.
   - Stablecoin depeg stress ($\pm 50\text{ bp}$ USDT/USDC shock) must not breach max drawdown.
3. **Overfitting statistics (`GROUND_TRUTH.md` §5–§6):**
   - Report Deflated Sharpe Ratio (DSR) at firm `REGISTRY_TRIALS` (`FIRM_SR_SD = 0.91`), Probabilistic Sharpe Ratio (PSR), and Probability of Backtest Overfitting (PBO via CSCV + purged K-fold with embargo).

### 5.3 Hard Kill Criteria

| Phase | Metric / Event | Kill Threshold | Action |
|---|---|---|---|
| Offline dev backtest | Net Sharpe / DSR / PSR | Sharpe $< 0.75$, or DSR $< 0.90$, or PSR $< 0.95$ | Kill strategy; do not open holdout |
| Offline dev stress | Double-cost or 1-bar-late Sharpe | $\le 0.0$ | Kill strategy |
| Offline dev control | Shuffled-label control margin | $< +2.0\text{ sd}$ over shuffled mean | Kill strategy |
| Offline dev risk | Bootstrap 95th-pct Max DD / Trades | Max DD $\ge 25\%$ or trades $< 100$ | Kill strategy (`PORTFOLIO_GATES`) |
| Sealed holdout (1 open) | Net Sharpe / Max DD | Sharpe $< 0.50$ or Max DD $\ge 10\%$ | Reject; no shadow promotion |
| Shadow / paper live | Unverified venue schedule | Any `venue_profiles.unverified(v)` unconfirmed | Block live promotion |
| Shadow / paper live | Realized vs L2-model slippage | $> 2.0\times$ modeled L2 impact over $\ge 30$ fills | Halt & re-spec |
| Shadow / paper live | Leg-failure / unhedged fill rate | $> 1.0\%$ of attempted pairs | Halt & re-spec |
| Shadow / paper live | Cross-venue equity recon drift | $> 5\text{ bp}$ unexplained drift or withdrawal lag $> 2\text{ h}$ | Halt / FLATTEN |
| Live risk guardrail | ADL band on any leg | `band_of(score) == "HIGH"` ($\ge 3.0$) | Reject new entries; alert / reduce |
