# Pre-Registration & Mathematical Specification: `prediction_market_arb` — Institutional Prediction Market Arbitrage Engine (Frontier Edge #8)

**Status:** DRAFT pre-registration only (`docs/pending/STRAT_PREDICTION_MARKET_ARB.md`). Not merged into `docs/HL_EDGE.md`, firm trial count in `apex/trials.py` unchanged, zero live order routing, zero wallet/key/network access.
**Implementation:** [`apex/strategies/prediction_market_arb.py`](../../apex/strategies/prediction_market_arb.py) (pure causal Python: stdlib + `numpy`/`scipy` only; zero network, zero disk I/O, JSON-safe outputs).
**Verification Suite:** [`tests/test_prediction_market_arb.py`](../../tests/test_prediction_market_arb.py) (offline deterministic depth-walk, fee-curve, mathematical-dominance, reflection-principle limit, bit-for-bit lookahead invariance, anti-double-counting, and AST zero-I/O safety tests).

---

## 1. Executive Hypothesis & Structural Edge Taxonomy

Prediction markets (Polymarket CLOB / NegRisk CTF Exchange, Kalshi CFTC-regulated DCM) price binary and multi-outcome event claims paying `$1.00` upon event resolution. Because retail order flow is fragmented across mutually exclusive outcomes, across isolated regulatory venues, and across structurally linked crypto-derivative markets (Deribit options), three strictly legal, structural pricing dislocations recur:

1. **Pillar 1 — Multi-Outcome Dutch-Book & NegRisk Complement Arbitrage:**
   Across $N \ge 2$ mutually exclusive, collectively exhaustive (MECE) outcomes on a single venue, exactly one outcome pays `$1.00` and all others pay `$0.00`. Whenever the finite-depth L2 ask sum plus fees falls below `$1.00` (`BUY_ALL_BUNDLE`), or the finite-depth L2 bid sum minus fees exceeds `$1.00` (`MINT_SELL_ALL` via full-set collateral splitting/minting), an arbitrageur locks in a deterministic dollar spread whose economic viability is governed by **annualized return on locked capital (ROE)** over `resolution_days`.
2. **Pillar 2 — Cross-Venue Identical-Event Spread Arbitrage (Polymarket vs. Kalshi):**
   When an identical binary event trades concurrently on Polymarket (USDC CLOB) and Kalshi (USD DCM), divergent participant bases cause $\text{Ask}^{\text{YES}}_A + \text{Ask}^{\text{NO}}_B < 1.00$. Realizability is governed strictly by finite L2 depth on both venues, asymmetric fee schedules (Kalshi's quadratic cent-rounded taker fee vs. Polymarket's symmetric CTF fee tier), cross-venue quote timestamp skew, and an explicit **resolution-rule mismatch risk haircut** (`resolution_risk_bp`) capturing oracle vs. DCM rulebook divergence.
3. **Pillar 3 — Crypto-Barrier Binary vs. Deribit Options Parity:**
   Prediction markets list crypto price-threshold binaries (`"Will BTC >= K on T?"`, European digital) and barrier binaries (`"Will BTC touch B before T?"`, One-Touch barrier) that are directly priced by Deribit's institutional options surface (SVI implied volatility $\sigma$). Because retail prediction-market participants routinely misprice log-normal drift/convexity and confuse European terminal probabilities with path-dependent one-touch hitting probabilities, comparing executable prediction-market bid/ask quotes against exact Black-Scholes European digital and Reiner-Rubinstein / reflection-principle one-touch fair values — after call/put-spread replication friction — isolates structural cross-market dislocations.

---

## 2. Clock Domains, Causality & Venue Verification Boundaries (`GROUND_TRUTH.md` §0, §1, §2, §6)

- **Time zone:** Naive UTC everywhere (`timestamp_ms`, `as_of_ms` in epoch milliseconds UTC).
- **Clock domains (never mixed):**
  - `timestamp_ms` on each L2 book represents the exchange/book snapshot timestamp.
  - `as_of_ms` (frame `timestamp_ms` in causal stream simulation) represents the local causal decision clock.
  - Any book with `book_ts > as_of_ms` violates causality and is strictly rejected (`future_timestamp`).
  - Any book older than `max_age_ms` (`as_of_ms - book_ts > max_age_ms`) is rejected (`stale_book`).
  - Across simultaneous legs (all $N$ outcomes in Dutch-Book, or Venue A + Venue B in Cross-Venue), timestamp skew $\max_i t_i - \min_i t_i > \text{max\_skew\_ms}$ (default `2000 ms`) is strictly rejected (`timestamp_skew_exceeded`).
- **Execution realism (zero mid-price fills):**
  - Every buy leg walks discrete ascending L2 ask levels (`asks`); every sell leg walks discrete descending L2 bid levels (`bids`).
  - Crossed books (`best_bid > best_ask`), out-of-range prices ($p \notin (0, 1)$), and thin/empty books are strictly rejected.
  - Prediction-market vs. options dislocation tests executable `pm_yes_ask` (for buys) and `pm_yes_bid` (for sells) — never `pm_mid`.
- **Anti-double-counting discipline in causal streams:**
  - Repeated polling snapshots of an unchanged orderbook state must never be traded twice. The causal stream simulator maintains a per-`(kind, market_id)` canonical SHA-256 fingerprint of the last consumed book state; identical unchanged books are rejected with `unchanged_book_already_consumed` until the book updates or clears.
- **Venue rule verification status (`GROUND_TRUTH.md` §1.2):**
  - Neither Polymarket nor Kalshi has an `order_path` in APEX, and Deribit options have `order_path = "none"` with unverified option fee schedules in `apex/venue_profiles.py`.
  - Fee formulas below model published exchange schedules as of research design (`0.07` Kalshi taker multiplier with cent ceiling; Polymarket `0.0` standard CLOB tier / symmetric CTF formula for fee-bearing markets) and **MUST be re-verified against live venue APIs/fee schedules before any paper or live execution work**.

---

## 3. Formal Mathematical Specification

### 3.1 Exact Venue Fee Models

#### Kalshi Quadratic Taker Fee (`kalshi_fee_usd`)
For a contract price $P \in [0, 1]$, quantity $Q \ge 0$ contracts, and venue multiplier $m \ge 0$ (default taker $m = 0.07$; maker $m = 0.0175$):
$$\text{fee}_{\text{Kalshi}}(P, Q; m) = \frac{\left\lceil 100 \cdot m \cdot Q \cdot P \cdot (1 - P) \right\rceil}{100}$$
- **Exact cent arithmetic (`GROUND_TRUTH.md` §0.2):** Computed in exact base-10 `Decimal` arithmetic with `ROUND_CEILING` to `$0.01` so IEEE-754 artifacts (e.g., `0.07 * 100 = 7.000000000000001`) never add spurious phantom cents.
- **Properties:**
  - Zero at boundaries: $\text{fee}_{\text{Kalshi}}(0, Q) = \text{fee}_{\text{Kalshi}}(1, Q) = 0$ and $\text{fee}_{\text{Kalshi}}(P, 0) = 0$.
  - Exact symmetry: $\text{fee}_{\text{Kalshi}}(P, Q) = \text{fee}_{\text{Kalshi}}(1 - P, Q)$.
  - Strict quadratic peak at $P = 0.50$: $P(1 - P)$ attains its unique global maximum $0.25$ at $P = 0.50$ (e.g. for $Q = 100, m = 0.07$, fee peaks at $\$1.75$ at $P = 0.50$ vs. $\$0.63$ at $P = 0.10$ or $P = 0.90$).
- **Multi-level fills:** When sweeping multiple discrete L2 price levels $\{(p_l, \Delta q_l)\}$, total fee is evaluated conservatively as $\sum_l \text{fee}_{\text{Kalshi}}(p_l, \Delta q_l)$ (by subadditivity of ceiling, $\sum_l \lceil x_l \rceil \ge \lceil \sum_l x_l \rceil$, never understating fees).

#### Polymarket CLOB Fee Tier (`polymarket_fee_usd`)
For a contract price $P \in [0, 1]$, quantity $Q \ge 0$ shares, and fee rate $r_f \ge 0$ (default $r_f = 0.0$ for zero-fee standard CLOB markets):
- Default CTF Exchange symmetric tier (`fee_mode = "ctf_min"`):
  $$\text{fee}_{\text{PM}}(P, Q; r_f) = r_f \cdot \min(P,\; 1 - P) \cdot Q$$
  Preserves YES/NO complement symmetry $\text{fee}_{\text{PM}}(P, Q) = \text{fee}_{\text{PM}}(1 - P, Q)$, vanishes as $P \to 0$ or $P \to 1$, and never exceeds the payout headroom near $0$ or $1$.
- Optional sensitivity modes: `"quadratic"` ($r_f \cdot P(1-P) \cdot Q$) and `"notional"` ($r_f \cdot P \cdot Q$).

---

### 3.2 Pillar 1 — Multi-Outcome Dutch-Book & NegRisk Complement Arbitrage (`detect_dutch_book_arb`)

Consider $N \ge 2$ MECE outcomes $i \in \{1, \dots, N\}$ with discrete L2 books $\mathcal{B}_i = (\text{bids}_i, \text{asks}_i, t_i)$, resolution lockup horizon $D = \text{resolution\_days} > 0$, capital budget $M = \text{max\_size\_usd} > 0$, minimum edge $e_{\min} \ge 0$, minimum annualized ROE $\text{ROE}_{\min}^{\text{ann}} \ge 0$, optional fixed transaction/gas cost $G \ge 0$, and per-level fee function $\phi(p, q)$.

For any bundle quantity $Q > 0$ (1 complete bundle = 1 share of every outcome $i = 1, \dots, N$, guaranteed terminal payout $\$1.00$):

#### Mode A: `BUY_ALL_BUNDLE` (Sweep Asks Across All $N$ Outcomes)
- Depth ceiling: $Q_{\text{depth}}^{\text{buy}} = \min_{i=1,\dots,N} \sum_{l \in \text{asks}_i} q_{i,l}^{\text{ask}}$.
- Walking ascending asks of outcome $i$ for quantity $Q \in (0, Q_{\text{depth}}^{\text{buy}}]$ consumes level fills $\{(p_{i,l}^{\text{ask}}, \Delta q_{i,l}(Q))\}$ with $\sum_l \Delta q_{i,l}(Q) = Q$:
  $$C_i^{\text{ask}}(Q) = \sum_l p_{i,l}^{\text{ask}}\,\Delta q_{i,l}(Q), \qquad \overline{p}_i^{\text{ask}}(Q) = \frac{C_i^{\text{ask}}(Q)}{Q}$$
  $$F_i^{\text{buy}}(Q) = \sum_l \phi\!\left(p_{i,l}^{\text{ask}},\, \Delta q_{i,l}(Q)\right), \qquad f_i^{\text{buy}}(Q) = \frac{F_i^{\text{buy}}(Q)}{Q}$$
- Capital deployed (locked until resolution or on-chain NegRisk merge):
  $$K_{\text{buy}}(Q) = \sum_{i=1}^N \bigl(C_i^{\text{ask}}(Q) + F_i^{\text{buy}}(Q)\bigr) + G \le M$$
- Exact net USD profit and effective per-bundle edge:
  $$\Pi_{\text{buy}}(Q) = Q - K_{\text{buy}}(Q), \qquad e_{\text{buy}}(Q) = 1.0 - \sum_{i=1}^N \bigl(\overline{p}_i^{\text{ask}}(Q) + f_i^{\text{buy}}(Q)\bigr) - \frac{G}{Q}$$
  Executable condition: $\sum_{i=1}^N (\overline{p}_i^{\text{ask}}(Q) + f_i^{\text{buy}}(Q)) + G/Q < 1.0 - e_{\min}$ (strictly $< 1.0$ when $e_{\min} = 0$) and $\Pi_{\text{buy}}(Q) > 0$.

#### Mode B: `MINT_SELL_ALL` (Mint Full Sets at `$1.00`, Sweep Bids Across All $N$ Outcomes)
- Depth ceiling: $Q_{\text{depth}}^{\text{sell}} = \min_{i=1,\dots,N} \sum_{l \in \text{bids}_i} q_{i,l}^{\text{bid}}$.
- Walking descending bids of outcome $i$ for quantity $Q \in (0, Q_{\text{depth}}^{\text{sell}}]$ yields proceeds $C_i^{\text{bid}}(Q)$, VWAP $\overline{p}_i^{\text{bid}}(Q) = C_i^{\text{bid}}(Q)/Q$, and fees $F_i^{\text{sell}}(Q) = \sum_l \phi(p_{i,l}^{\text{bid}}, \Delta q_{i,l}(Q))$, $f_i^{\text{sell}}(Q) = F_i^{\text{sell}}(Q)/Q$.
- Minting collateral / capital required:
  $$K_{\text{sell}}(Q) = Q + G \le M$$
- Exact net USD profit and effective per-bundle edge:
  $$\Pi_{\text{sell}}(Q) = \sum_{i=1}^N \bigl(C_i^{\text{bid}}(Q) - F_i^{\text{sell}}(Q)\bigr) - K_{\text{sell}}(Q), \qquad e_{\text{sell}}(Q) = \sum_{i=1}^N \bigl(\overline{p}_i^{\text{bid}}(Q) - f_i^{\text{sell}}(Q)\bigr) - 1.0 - \frac{G}{Q}$$
  Executable condition: $\sum_{i=1}^N (\overline{p}_i^{\text{bid}}(Q) - f_i^{\text{sell}}(Q)) - G/Q > 1.0 + e_{\min}$ and $\Pi_{\text{sell}}(Q) > 0$.

#### Annualized ROE & Exact Breakpoint Size Optimization
For either mode with capital deployed $K(Q) > 0$ and lockup horizon $D = \text{resolution\_days} > 0$:
$$\text{ROE}_{\text{simple}}(Q) = \frac{\Pi(Q)}{K(Q)}, \qquad \text{ROE}_{\text{ann}}(Q) = \frac{\Pi(Q)}{K(Q)} \cdot \frac{365.0}{D}$$
*(Simple linear annualization avoids exponential overflow at sub-day horizons, guarantees JSON finiteness, and aligns with APEX's 365-day annualization convention in `GROUND_TRUTH.md` §1.2. On venues supporting atomic on-chain CTF merge/split, `resolution_days` may be set to effective settlement/rebalance lockup rather than event expiry.)*

Because marginal L2 ask prices are non-decreasing (and bid prices non-increasing) in $Q$, cumulative gross surplus is piecewise-linear and concave across the sorted union of cumulative L2 depth breakpoints $\{b_1, \dots, b_m\} \subseteq (0, Q_{\text{depth}}]$ across all $N$ outcomes, augmented with the exact capital-cap root $Q_{\text{cap}} = \sup\{Q : K(Q) \le M\}$ solved via monotonic bisection. Evaluating every candidate breakpoint $Q \in \{b_1, \dots, b_m, Q_{\text{cap}}\}$ satisfying $K(Q) \le M$, $\Pi(Q) > 0$, $e(Q) \ge e_{\min}$, and $\text{ROE}_{\text{ann}}(Q) \ge \text{ROE}_{\min}^{\text{ann}}$, and maximizing hurdle-adjusted economic value added $\text{EVA}(Q) = \Pi(Q) - (\text{ROE}_{\min}^{\text{ann}} \cdot \frac{D}{365})\, K(Q)$ (which reduces identically to $\Pi(Q)$ when $\text{ROE}_{\min}^{\text{ann}} = 0$, tie-breaking on higher $\Pi(Q)$ then smaller $K(Q)$), automatically stops before negatively-margined or sub-hurdle deep levels while correctly amortizing discrete cent-rounded fees.

---

### 3.3 Pillar 2 — Cross-Venue Identical-Event Spread Arbitrage (`detect_cross_venue_event_arb`)

Given Venue A's YES L2 book $\mathcal{B}_A^{\text{YES}}$ with fee function $\phi_A$, Venue B's NO L2 book $\mathcal{B}_B^{\text{NO}}$ with fee function $\phi_B$, lockup $D = \text{resolution\_days} > 0$, resolution-rule divergence haircut $r_{\text{res}} = \text{resolution\_risk\_bp} / 10{,}000$, and timestamp skew limit $\Delta t_{\max} = \text{max\_skew\_ms}$:

1. **Clock & Skew Gate:** Require $|t_A - t_B| \le \Delta t_{\max}$ (and if `as_of_ms` is present, $0 \le \text{as\_of\_ms} - t_k \le \text{max\_age\_ms}$ for $k \in \{A, B\}$).
2. **Matched Depth Walk:** For $Q \in (0, \min(Q_{\text{depth},A}^{\text{ask}}, Q_{\text{depth},B}^{\text{ask}})]$:
   - Buy $Q$ YES on Venue A walking $\text{asks}_A$: cost $C_A(Q)$, VWAP $\overline{p}_A(Q) = C_A(Q)/Q$, fee $F_A(Q)$.
   - Buy $Q$ NO on Venue B walking $\text{asks}_B$: cost $C_B(Q)$, VWAP $\overline{p}_B(Q) = C_B(Q)/Q$, fee $F_B(Q)$.
   - Total deployed capital: $K(Q) = C_A(Q) + F_A(Q) + C_B(Q) + F_B(Q) \le M$.
   - Nominal (zero-divergence) net profit: $\Pi_{\text{nom}}(Q) = Q - K(Q)$.
   - Resolution-rule mismatch haircut: $H_{\text{res}}(Q) = r_{\text{res}} \cdot Q$ (expected dollar loss from oracle vs. DCM rulebook wording divergence where both legs settle `$0.00`).
   - Risk-adjusted net profit:
     $$\Pi_{\text{adj}}(Q) = Q \cdot (1.0 - r_{\text{res}}) - K(Q) = Q \cdot \left(1.0 - \overline{p}_A(Q) - \overline{p}_B(Q) - \frac{F_A(Q) + F_B(Q)}{Q} - r_{\text{res}}\right)$$
   - Executable iff $\Pi_{\text{adj}}(Q^*) > 0$ (and $\text{ROE}_{\text{ann}}(Q^*) = (\Pi_{\text{adj}}(Q^*)/K(Q^*)) \cdot (365/D) \ge \text{ROE}_{\min}^{\text{ann}}$), with $Q^*$ selected over exact merged L2 depth breakpoints and capital cap $K(Q) \le M$.

---

### 3.4 Pillar 3 — Crypto-Barrier Binary vs. Deribit Options Parity

Under the risk-neutral GBM measure $\mathbb{Q}$ with spot $S > 0$, strike/barrier $K$ (or $B$) $> 0$, time to expiry $T > 0$ (years), Deribit SVI implied volatility $\sigma > 0$, and risk-free rate $r \ge 0$:
$$dS_t = r S_t\,dt + \sigma S_t\,dW_t^{\mathbb{Q}}, \qquad \ln\!\left(\frac{S_t}{S}\right) = \nu t + \sigma W_t^{\mathbb{Q}}, \qquad \nu = r - \frac{1}{2}\sigma^2$$

#### 1. European Cash-or-Nothing Digital (`"Will BTC >= K on T?"` / `"<= K"`)
$$d_1 = \frac{\ln(S/K) + (r + \tfrac{1}{2}\sigma^2) T}{\sigma\sqrt{T}}, \qquad d_2 = d_1 - \sigma\sqrt{T} = \frac{\ln(S/K) + (r - \tfrac{1}{2}\sigma^2) T}{\sigma\sqrt{T}}$$
- `direction = "above"` ($\mathbf{1}_{S_T \ge K}$):
  $$P_{\text{dig}}^{\text{above}} = \Phi(d_2), \qquad V_{\text{dig}}^{\text{above}} = e^{-rT}\,\Phi(d_2)$$
- `direction = "below"` ($\mathbf{1}_{S_T \le K}$):
  $$P_{\text{dig}}^{\text{below}} = \Phi(-d_2), \qquad V_{\text{dig}}^{\text{below}} = e^{-rT}\,\Phi(-d_2)$$
- **ATM Zero-Vol Limit:** At $S = K, r = 0$: $d_2 = -\frac{1}{2}\sigma\sqrt{T} \xrightarrow{\sigma \to 0^+} 0 \implies P_{\text{dig}} \to \Phi(0) = 0.5$.

#### 2. Reflection-Principle & Reiner-Rubinstein One-Touch Barrier (`"Will BTC touch B before T?"`)
- **Already-touched boundary:** If (`direction = "above"` and $S \ge B$) or (`direction = "below"` and $S \le B$), hitting occurs at $\tau = 0$: $P_{\text{touch}} = 1.0$, $V_{\text{OT,hit}} = 1.0$, $V_{\text{OT,exp}} = e^{-rT}$.
- **Out-of-the-money barrier** ($s = +1$ for `above` with $S < B$; $s = -1$ for `below` with $S > B$; positive log-distance $b = s \ln(B/S) > 0$; effective drift $\nu_{\text{eff}} = s \nu$):
  - **Exact Undiscounted Hitting Probability (Reflection Principle + Girsanov):**
    $$P_{\text{touch}} = \Phi\!\left(\frac{-b + \nu_{\text{eff}} T}{\sigma\sqrt{T}}\right) + \exp\!\left(\frac{2 \nu_{\text{eff}} b}{\sigma^2} + \ln \Phi\!\left(\frac{-b - \nu_{\text{eff}} T}{\sigma\sqrt{T}}\right)\right)$$
    Evaluated in log-space via `scipy.special.log_ndtr` so the exponent $\frac{2\nu_{\text{eff}} b}{\sigma^2} + \ln\Phi(\cdot) \le 0$ never overflows even for deep OTM barriers or small $\sigma$.
    Notice that the first term equals $P_{\text{dig}}$ identically ($\Phi(d_2)$ for `above`, $\Phi(-d_2)$ for `below`), and the second term is strictly positive for $T > 0, \sigma > 0$, proving **strict mathematical dominance**:
    $$P_{\text{touch}}(S, B, T, \sigma, r) > P_{\text{dig}}(S, B, T, \sigma, r) \quad \forall\ \text{OTM } B,\; T > 0,\; \sigma > 0$$
  - **Exact Reiner-Rubinstein (1991) Hit-at-Touch Present Value** (immediate `$1.00` payout at first passage $\tau \le T$; $\mu = \frac{r - \frac{1}{2}\sigma^2}{\sigma^2}$, $\lambda = \sqrt{\mu^2 + \frac{2r}{\sigma^2}}$, $\eta = -s$):
    $$V_{\text{OT,hit}} = \exp\!\left((\mu + \lambda)\ln\!\frac{B}{S} + \ln\Phi\!\left(\eta\!\left(\frac{\ln(B/S)}{\sigma\sqrt{T}} + \lambda\sigma\sqrt{T}\right)\right)\right) + \exp\!\left((\mu - \lambda)\ln\!\frac{B}{S} + \ln\Phi\!\left(\eta\!\left(\frac{\ln(B/S)}{\sigma\sqrt{T}} - \lambda\sigma\sqrt{T}\right)\right)\right)$$
    At $r = 0$, $\mu = -\frac{1}{2}$, $\lambda = +\frac{1}{2}$, and $V_{\text{OT,hit}} = V_{\text{OT,exp}} = P_{\text{touch}} = \Phi(d_2) + \frac{S}{B}\Phi(d_1)$ (for `above`, $S < B$) or $\Phi(-d_2) + \frac{S}{B}\Phi(-d_1)$ (for `below`, $S > B$). For $r > 0$, $V_{\text{OT,hit}} \ge e^{-rT} P_{\text{touch}} \ge e^{-rT} P_{\text{dig}} = V_{\text{dig}}$.

#### 3. Static Call/Put-Spread Replication Bounds & Semi-Static Barrier Hedge Legs
With half-width $\Delta K = w \cdot K$ (default $w = 0.01$, ensuring $K - \Delta K > 0$):
- **European Digital (`above`):** By strict convexity of Black-Scholes call price $C(K)$ in strike $K$:
  $$\underbrace{\frac{C(K) - C(K + \Delta K)}{\Delta K}}_{\text{Sub-replicating lower bound } V_{\text{low}}} \;\le\; e^{-rT}\Phi(d_2) \;\le\; \underbrace{\frac{C(K - \Delta K) - C(K)}{\Delta K}}_{\text{Super-replicating upper bound } V_{\text{high}}}$$
  with centered call-spread estimate $V_{\text{ctr}} = \frac{C(K - \Delta K) - C(K + \Delta K)}{2\Delta K} = \frac{1}{2}(V_{\text{low}} + V_{\text{high}})$ (Long $\frac{1}{2\Delta K}$ Call at $K - \Delta K$, Short $\frac{1}{2\Delta K}$ Call at $K + \Delta K$). Symmetrically, `"below"` uses Put spreads on $[K - \Delta K, K + \Delta K]$.
- **One-Touch Semi-Static Reflection Hedge ($r = 0$ exact decomposition):**
  Using $C(B)/B = (S/B)\Phi(d_1) - \Phi(d_2)$ (and $P(B)/B = \Phi(-d_2) - (S/B)\Phi(-d_1)$):
  $$P_{\text{touch}}^{\text{above}} = 2\,\Phi(d_2) + \frac{C(B)}{B}, \qquad P_{\text{touch}}^{\text{below}} = 2\,\Phi(-d_2) - \frac{P(B)}{B}$$
  At touch ($S_\tau = B$) for ANY remaining time $\tau \in [0, T]$, this portfolio marks to **exactly `$1.00`** under flat Black-Scholes vol ($r = 0$) and expires at `$0.00` if $B$ is never touched. Replicating the $2\times$ digital term with a $2\times$ tight call/put spread on $[B - \Delta K, B + \Delta K]$ plus $\pm 1/B$ vanilla option at $B$ provides explicit executable Deribit hedge legs.

#### 4. Dislocation Detector (`detect_prediction_vs_options_dislocation`)
Given executable prediction-market quotes $(\text{bid}_{\text{PM}}, \text{ask}_{\text{PM}})$ with $0 \le \text{bid}_{\text{PM}} \le \text{ask}_{\text{PM}} \le 1$, options-implied fair value $p^*$, and replication friction $c_{\text{rep}} = \text{replication\_cost\_bp} / 10{,}000$:
- `BUY_PM_YES_SELL_OPT_SYNTHETIC`: net edge $e_{\text{buy}} = p^* - \text{ask}_{\text{PM}} - c_{\text{rep}} > e_{\min}$.
- `SELL_PM_YES_BUY_OPT_SYNTHETIC`: net edge $e_{\text{sell}} = \text{bid}_{\text{PM}} - p^* - c_{\text{rep}} > e_{\min}$.
- Never evaluates execution against `pm_mid`.

---

## 4. Honest Failure Modes & Unpriced Live Risks

1. **Non-Atomic Leg Risk (Partial Fills Across Outcomes or Venues):**
   Neither multi-outcome CLOB bundles nor Polymarket-vs-Kalshi pairs execute atomically on a single matching engine. Sweeping outcomes $1 \dots N-1$ while outcome $N$'s top level is snatched away leaves an unhedged directional binary position. Live deployment requires IOC/FOK leg orchestration, partial-fill unwind logic, and liquidity buffer haircuts (sizing well below 100% of visible top-of-book depth).
2. **Resolution-Rule & Oracle Divergence Risk (Cross-Venue):**
   Polymarket resolves via UMA Optimistic Oracle (subject to dispute periods and wording interpretation) whereas Kalshi resolves under CFTC-regulated contract rules. Extreme rulebook edge cases can cause both YES on Venue A and NO on Venue B to settle `$0.00` — a $100\%$ loss of deployed capital. `resolution_risk_bp` is a linear expected-loss reserve, NOT a guarantee against tail wording mismatch; manual rulebook equivalence verification is mandatory before enabling any cross-venue pair.
3. **Capital Lockup & Opportunity Cost:**
   Holding Dutch-Book or cross-venue bundles until expiry ties up USDC/USD collateral for `resolution_days`, earning zero DeFi/T-bill yield (unless the venue pays interest on posted collateral or supports instant CTF merge). A nominal 2% spread locked for 180 days yields only 4.1% annualized ROE — below risk-free T-bills — which is why `min_ann_roe` gating is mandatory.
4. **Deribit Smile Skew, Pin Risk & Jump-Through-Barrier Risk (Pillar 3):**
   - Black-Scholes uses a single flat IV $\sigma$ at strike $K$. On Deribit, the skew slope $\frac{\partial \sigma}{\partial K}$ shifts true digital fair value by $-\text{Vega}_{\text{vanilla}} \cdot \frac{\partial \sigma}{\partial K}$ (the **skew adjustment** to a digital option!). Ignoring negative/positive skew near $K$ can turn an apparent 100 bp dislocation into a losing hedge. Call-spread replication automatically incorporates smile prices when priced off the live SVI surface, and `replication_cost_bp` (default `150 bp`) buffers skew + spread friction.
   - **Jump / discrete monitoring risk on One-Touch:** Continuous GBM assumes spot touches $B$ without gapping through it and that the semi-static reflection hedge can be unwound at $S_\tau = B$ at constant IV. A violent crypto gap past $B$ accompanied by an IV spike causes hedge slippage and vega/vol-of-vol error.
   - **Discrete settlement index mismatch:** Prediction markets may reference Binance spot, Coinbase, or CoinGecko rather than Deribit's composite BTC/ETH index; basis divergence at expiry creates pin risk near $K$.
   - **Coin-margined inverse settlement:** Standard Deribit BTC/ETH options are inverse-settled in BTC/ETH; production hedges must either use USDC-settled linear options or adjust notional dynamically for quanto/collateral covariance.
5. **Unverified Venue Fee Schedules & Regulatory Scope:**
   Kalshi and Polymarket fee schedules, geofencing/regulatory eligibility, withdrawal latencies, and Polygon/USDC bridge costs must be verified prior to any paper/live integration (`GROUND_TRUTH.md` §1.2, §5).

---

## 5. Pre-Registration Validation Protocol & Kill Criteria (`GROUND_TRUTH.md` §5, §6)

### 5.1 Mandatory Offline Verification (Implemented in `tests/test_prediction_market_arb.py`)
1. Fair MECE bundle ($\sum = 1.0$) returns `executable=False`; mispriced bundle ($\sum = 0.94$) walks finite L2 depth and computes exact net profit and annualized ROE.
2. Kalshi quadratic fee peaks strictly at $P = 0.50$, satisfies exact symmetry $f(P) = f(1-P)$, and rounds cleanly to cents without IEEE-754 float artifacts.
3. Cross-venue arbitrage rejects when fees + `resolution_risk_bp` exceed gross spread, and rejects skewed/stale quotes.
4. One-Touch probability strictly dominates European digital probability for identical OTM barriers ($P_{\text{touch}} > P_{\text{dig}}$); exact boundary limits $P_{\text{touch}}(S = B) = 1.0$ and $P_{\text{dig}}(S = K, r = 0, \sigma \to 0^+) \to 0.5$; exact call/put-spread sandwich $V_{\text{low}} \le V_{\text{dig}} \le V_{\text{high}}$ and semi-static reflection identity.
5. **Mandatory lookahead shuffling test (`GROUND_TRUTH.md` §0.2, §6.5):** Scrambling, mutating, or appending frames strictly after $t_0$ leaves every stream decision, cumulative PnL, and metric at $\le t_0$ bit-for-bit invariant.
6. Unchanged repeated book snapshots are never double-counted.
7. Static AST safety audit confirms zero network, disk I/O, wallet, key, or live execution imports/tokens.

### 5.2 Real-Data Research Bar & Kill Criteria (Future Pre-Registered Evaluation)
- **Data requirements:** Synchronized timestamped L2 snapshots (`exch_ms` + `recv_ms`) across Polymarket CLOB, Kalshi orderbooks, and Deribit SVI options chains; 60/40 chronological dev/locked-holdout split recorded via `apex.validation.holdout.open_once`.
- **Pass bar:** Positive net Sharpe and realized annualized ROE $> 10\%$ after $2\times$ modeled fees/replication costs and realistic execution latency ($+250\text{ ms}$ quote delay); `PORTFOLIO_GATES` (`GROUND_TRUTH.md` §5: Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ at live firm `REGISTRY_TRIALS`, bootstrap 95th-pct max DD $< 25\%$, $\ge 100$ independent trades).
- **Immediate kill criteria:** Any lookahead violation; unhedged leg-failure loss rate exceeding gross spread under realistic IOC fill-rate replay; cross-venue wording divergence exceeding `resolution_risk_bp`; or negative net expectancy at $2\times$ replication friction on development data.
- **Authorization boundary:** Passing research gates earns **only** an offline/paper shadow trial — never live orders, funding transfers, or venue account integration without explicit owner authorization.
