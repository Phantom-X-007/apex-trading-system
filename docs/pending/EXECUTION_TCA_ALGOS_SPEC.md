# APEX Institutional Execution Quality, TCA & Algorithmic Execution Simulator — Mathematical Specification

- **Status:** Pending spec (offline research & execution analytics module; zero live order path)
- **Target module:** `apex/execution/tca_and_algos.py`
- **Test suite:** `tests/test_tca_and_algos.py`
- **Dependencies:** Python stdlib (`dataclasses`, `decimal`, `math`, `bisect`, `typing`) + `numpy` only. Zero network calls, zero disk I/O, deterministic and JSON-safe outputs.

---

## 0. Domain Boundaries, Conventions & Ground Truth Alignment

This specification obeys `docs/GROUND_TRUTH.md` (§0, §1, §3, §6):

- **Offline-only pure analytics:** All functions are pure transformations from explicit in-memory inputs (`BookFrame` sequences, parameter scalars, `FillEvent` sequences) to immutable dataclasses or JSON-safe Python dicts. No live runners, signers, or exchange APIs are touched.
- **Time & causality:** Timestamps are integer epoch milliseconds in naive UTC (`timestamp_ms`). Sequences must be ordered non-decreasing in time (`t_0 <= t_1 <= ... <= t_{M-1}`). Following `GROUND_TRUTH.md` §2, a bar's `trade_volume_base` labelled at `t_i` is treated conservatively as the volume of the bar opening at `t_i` (not yet known at `t_i`), so strictly causal volume-dependent rules (POV and online VWAP) read only strictly prior intervals `k < i` (plus any explicit `prior_interval_volume` observed before `t_0`).
- **Side sign convention:**
  $$s = \begin{cases} +1 & \text{if side} = \text{"buy"} \\ -1 & \text{if side} = \text{"sell"} \end{cases}$$
- **Units:**
  - Base asset quantity $q$: base units (e.g., BTC, ETH).
  - Price $P$: quote USD per base unit.
  - Notional: $q \cdot P$ in USD.
  - Basis points (bp): $1\text{ bp} = 10^{-4} = 0.01\%$.
  - Time intervals and markout horizons: seconds (`dt_s`, `horizon_s`).
- **Fee & rebate sign convention:**
  - `fee_bp > 0`: fee **paid** to venue (increases execution cost / Implementation Shortfall). Default Hyperliquid perp base tier: `taker_fee_bp = 4.5`, `maker_fee_bp = 1.5` (`GROUND_TRUTH.md` §1.1).
  - `fee_bp < 0`: maker **rebate received** from venue (reduces Implementation Shortfall).
  - Signed USD fee: $\text{fee\_usd} = q \cdot P_{\text{fill}} \cdot \frac{\text{fee\_bp}}{10^4}$.
- **Minimum notional default:** `min_notional_usd = 10.0` (Hyperliquid `MIN_ORDER_USD`, `GROUND_TRUTH.md` §1.1).

---

## 1. Almgren-Chriss (2000) Optimal Execution Trajectory

### 1.1 State Space & Price Dynamics

Consider acquiring or liquidating $X = \text{total\_qty} > 0$ base units over $N = \text{n\_slices} \ge 1$ discrete intervals of duration $\tau = \text{dt\_s} > 0$ (total horizon $T = N\tau$, grid times $t_j = j\tau$ for $j = 0, 1, \dots, N$).

Let $x_j$ be the remaining inventory after period $j$, with boundary conditions $x_0 = X$ and $x_N = 0$, and let $n_k = x_{k-1} - x_k$ be the quantity traded during interval $k \in \{1, \dots, N\}$ (trading rate $v_k = n_k / \tau$).

Market parameters are specified in **scale-invariant fractional price space** and converted to dollar price space via initial mid price $S_0 = \text{mid\_price} > 0$:

| Parameter | Symbol | Input Units | Dollar-Space Conversion |
|---|---|---|---|
| Volatility | $\sigma$ (`sigma_per_sqrt_s`) | $\text{s}^{-1/2}$ (fractional return vol / $\sqrt{\text{s}}$) | $\sigma_\$ = S_0 \sigma \;\; [\$/(\text{unit}\cdot\sqrt{\text{s}})]$ |
| Permanent impact | $\gamma$ (`gamma_perm`) | $\text{unit}^{-1}$ (fractional $\Delta S / S_0$ per unit) | $\gamma_\$ = S_0 \gamma \;\; [\$/\text{unit}^2]$ |
| Temporary impact | $\eta$ (`eta_temp`) | $\text{s}\cdot\text{unit}^{-1}$ (fractional $\Delta \tilde{S}/S_0$ per unit/s) | $\eta_\$ = S_0 \eta \;\; [\$\cdot\text{s}/\text{unit}^2]$ |
| Risk aversion | $\lambda$ (`risk_aversion`) | $\text{USD}^{-1}$ ($\lambda \ge 0$) | $\lambda \;\; [\text{USD}^{-1}]$ |

*(Note: when $S_0 = 1.0$, fractional-space and canonical dollar-space parameters coincide identically.)*

In Almgren & Chriss (2000, *Journal of Risk* 3(2), 5–39), the equilibrium price evolves as arithmetic Brownian motion with linear permanent impact:
$$S_k = S_{k-1} + \sigma_\$ \tau^{1/2} \xi_k - s \cdot \gamma_\$ n_k, \qquad \xi_k \stackrel{\text{i.i.d.}}{\sim} (0, 1)$$
(written with $s = -1$ for liquidation, $+1$ for acquisition so permanent impact moves price adversely). The realized execution price during interval $k$ incurs linear temporary impact proportional to the trading rate $v_k = n_k / \tau$:
$$\tilde{S}_k = S_{k-1} + s \cdot \frac{\eta_\$}{\tau} n_k$$

### 1.2 Expected Impact Cost, Timing Risk Variance & Convexity Condition

Define the effective discrete temporary impact coefficient:
$$\tilde{\eta}_\$ = \eta_\$ - \frac{1}{2}\gamma_\$ \tau = S_0 \left(\eta - \frac{1}{2}\gamma\tau\right)$$

**Convexity requirement:** For the discrete execution cost functional to be strictly convex (Almgren-Chriss 2000 §2.2), we require $\tilde{\eta}_\$ > 0$ (equivalently $\eta > \frac{1}{2}\gamma\tau$). Inputs violating $\tilde{\eta}_\$ > 0$ are rejected with `ValueError`.

Applying summation by parts to the Implementation Shortfall $C(x) = s \sum_{k=1}^N n_k (\tilde{S}_k - S_0)$ yields the exact discrete-time moments:

1. **Expected Permanent Impact Cost (USD):**
   $$E[C_{\text{perm}}] = \frac{1}{2}\gamma_\$ X^2$$
2. **Expected Effective Temporary Impact Cost (USD):**
   $$E[C_{\text{temp}}] = \frac{\tilde{\eta}_\$}{\tau} \sum_{k=1}^N n_k^2$$
3. **Total Expected Impact Cost (USD & bp):**
   $$E[C(x)] = \frac{1}{2}\gamma_\$ X^2 + \frac{\tilde{\eta}_\$}{\tau} \sum_{k=1}^N n_k^2, \qquad E[C]_{\text{bp}} = \frac{E[C(x)]}{X S_0} \cdot 10^4$$
   *(Check for $N=1$, $n_1 = X$: $E[C] = \frac{1}{2}\gamma_\$ X^2 + \frac{\eta_\$ - \frac{1}{2}\gamma_\$\tau}{\tau} X^2 = \frac{\eta_\$}{\tau} X^2$.)*
4. **Timing Risk Variance (USD$^2$) & Standard Deviation (USD, bp):**
   $$V[C(x)] = \sigma_\$^2 \tau \sum_{k=1}^{N-1} x_k^2, \qquad \operatorname{SD}[C]_{\$} = \sqrt{V[C(x)]}, \qquad \operatorname{SD}[C]_{\text{bp}} = \frac{\sqrt{V[C(x)]}}{X S_0} \cdot 10^4$$

### 1.3 Analytical Discrete-Time $\sinh$ Optimal Schedule

Minimizing the mean-variance utility $U(x) = E[C(x)] + \lambda V[C(x)]$ yields the discrete Euler-Lagrange recurrence:
$$\frac{x_{j-1} - 2x_j + x_{j+1}}{\tau^2} = \tilde{\kappa}^2 x_j, \qquad j = 1, \dots, N-1, \qquad \tilde{\kappa}^2 = \frac{\lambda \sigma_\$^2}{\tilde{\eta}_\$}$$

The exact discrete decay rate $\kappa \ge 0$ satisfies:
$$\cosh(\kappa \tau) = 1 + \frac{1}{2}\tilde{\kappa}^2 \tau^2 \iff \kappa = \frac{2}{\tau}\operatorname{arcsinh}\!\left(\frac{\tilde{\kappa}\tau}{2}\right)$$
(Using $2\operatorname{arcsinh}(\tilde{\kappa}\tau/2)$ avoids catastrophic cancellation in $\operatorname{arccosh}(1 + u)$ for small $\tilde{\kappa}\tau$.)

- **Risk-neutral limit ($\lambda = 0$ or $\sigma = 0$, hence $\kappa = 0$):**
  $$x_j = X\left(1 - \frac{j}{N}\right), \qquad n_k = \frac{X}{N} \quad (\text{exact TWAP})$$
- **Risk-averse solution ($\kappa > 0$):**
  $$x_j = X \frac{\sinh(\kappa (T - t_j))}{\sinh(\kappa T)}, \qquad n_k = x_{k-1} - x_k = X \frac{2\sinh(\frac{1}{2}\kappa\tau)}{\sinh(\kappa T)}\cosh\!\left(\kappa\left(T - \left(k - \frac{1}{2}\right)\tau\right)\right)$$
- **Numerically stable evaluation for arbitrary $\kappa T \in (0, \infty)$:**
  $$\frac{\sinh(\kappa(T - t_j))}{\sinh(\kappa T)} = e^{-\kappa t_j} \frac{-\operatorname{expm1}(-2\kappa(T - t_j))}{-\operatorname{expm1}(-2\kappa T)}$$
  which never overflows float64 even for $\kappa T > 10^4$ (cleanly converging to $x_0 = X, x_1 = \dots = x_N = 0$, $n_1 = X$) and preserves full precision as $\kappa T \to 0^+$.

### 1.4 Efficient Frontier

Varying $\lambda \in [0, \infty)$ traces a strictly convex efficient frontier in $(\operatorname{SD}[C], E[C])$ or $(V[C], E[C])$ space:
- As $\lambda$ increases: $\kappa$ strictly increases, $n_1 / X$ (front-load fraction) strictly increases, remaining inventory $x_j$ ($1 \le j \le N-1$) strictly decreases, so $V[C]$ **strictly decreases** while $E[C]$ **strictly increases** (for $N \ge 2, \sigma > 0$).
- When `frontier_lambdas` is omitted, a scale-free default grid is constructed from dimensionless urgencies $u = \tilde{\kappa} T \in \{0, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0\}$ via $\lambda(u) = \frac{u^2 \tilde{\eta}_\$}{\sigma_\$^2 T^2}$, merged with the caller's `risk_aversion`.

---

## 2. Discrete L2 Orderbook Walk & Microstructure Rules

### 2.1 `BookFrame` Schema

Each `BookFrame` is an immutable snapshot at `timestamp_ms`:
- `bids`: descending `(price, size_base)` levels (best bid first).
- `asks`: ascending `(price, size_base)` levels (best ask first).
- `trade_volume_base`: non-negative traded market volume (base units) in the interval labelled by `timestamp_ms`.
- `venue`, `maker_fee_bp`, `taker_fee_bp`, `tick_size > 0`, `lot_size > 0`, `min_notional_usd >= 0`.
- Valid mid price exists iff both sides are non-empty and uncrossed (`best_bid < best_ask`): $m = \frac{1}{2}(\text{best\_bid} + \text{best\_ask})$.

### 2.2 Precision, Rounding, Non-Mid Guarantee & Rejections

All tick and lot rounding uses exact `decimal.Decimal` arithmetic (with a $10^{-12}$-step guard against binary float representation noise):

1. **Lot rounding (quantity):** Always rounded **down** (`ROUND_FLOOR`) to an integer multiple of `lot_size` so executions never exceed available book depth, target size, or POV caps.
2. **Tick rounding (price):**
   - Taker buy walking asks: level price rounded **up** (`ROUND_CEILING`) to `tick_size` (never better than book ask; strictly $\ge \text{best\_ask} > m$).
   - Taker sell walking bids: level price rounded **down** (`ROUND_FLOOR`) to `tick_size` (never better than book bid; strictly $\le \text{best\_bid} < m$).
   - Passive post-only buy: rounded **down** (`ROUND_FLOOR`) to `tick_size` and strictly clamped $\le \text{best\_ask} - \text{tick\_size}$ (`GROUND_TRUTH.md` §0.2).
   - Passive post-only sell: rounded **up** (`ROUND_CEILING`) to `tick_size` and strictly clamped $\ge \text{best\_bid} + \text{tick\_size}$.
   - **Never fills at mid:** Every taker fill crosses at least the half-spread; every passive maker order rests at or behind the near touch (`peg_offset_ticks >= 0`).
3. **L2 Walk & Partial Fills:** A taker child order walks discrete levels sequentially until either the rounded order size is filled, the optional price limit / `max_slippage_bp` cap is reached, or book depth is exhausted. Exhausting depth produces a realistic **partial fill** (`filled_qty < target_slice_qty`), leaving the residual in `remaining_qty`.
4. **Minimum Notional & Rejection Taxonomy:** Every child order must satisfy `notional_usd >= min_notional_usd` (for taker fills: realized `filled_notional >= min_notional_usd`; for passive orders: placed `rest_qty * rest_px >= min_notional_usd`). Violations are never silently filled; they emit structured `RejectionEvent` records with explicit codes:
   - `crossed_book_rejected`
   - `empty_book_rejected`
   - `below_lot_size_rejected`
   - `no_liquidity_within_limit`
   - `min_notional_rejected`
   - `post_only_would_cross_rejected`

---

## 3. Algorithmic Execution Simulators

All 6 simulators operate deterministically over `BookFrame` sequences, support both `"buy"` and `"sell"`, track `fills`, `rejections`, `filled_qty`, `unfilled_qty`, and `fill_rate`, and strictly forbid access to future frames `t' > t`.

### 3.1 TWAP (`simulate_twap`)
- At frame $i \in \{0, \dots, M-1\}$:
  - With `catch_up=True` (default): $q^{\text{target}}_i = \frac{Q_{\text{rem}}}{M - i}$ (equals $X/M$ when fully filled each step; smoothly redistributes partial-fill shortfalls across remaining slices).
  - With `catch_up=False`: $q^{\text{target}}_i = \min(Q_{\text{rem}}, X / M)$.
- Executes each slice via L2 taker walk.

### 3.2 VWAP (`simulate_vwap`)
- **Explicit historical profile (`volume_profile` provided):** Uses an *a priori* historical session volume profile $p_0, \dots, p_{M-1}$ ($p_i \ge 0$, $\sum p_i > 0$, estimated from prior days/sessions—never current-tape future volumes). Normalized weights $w_i = p_i / \sum_j p_j$, remaining weight $W_{\text{rem},i} = \sum_{j=i}^{M-1} w_j$, slice target $q^{\text{target}}_i = Q_{\text{rem}} \cdot \frac{w_i}{W_{\text{rem},i}}$.
- **Strictly causal online mode (`volume_profile=None`):** Uses ONLY strictly prior completed interval volumes $v_0, \dots, v_{i-1}$ (seeded by optional `prior_interval_volume`). At step $i < M - 1$, computes relative activity $\alpha_i = \operatorname{clip}(v_{\text{last}} / \bar{v}_{\text{prior}}, 0.25, 2.5)$ (or $1.0$ if no prior positive volume) and targets $\min(Q_{\text{rem}}, \frac{Q_{\text{rem}}}{M - i}\alpha_i)$; at $i = M - 1$, targets $Q_{\text{rem}}$. Future frames $t' > t_i$ are never read.

### 3.3 POV — Percentage of Volume (`simulate_pov`)
- Participation rate $\rho \in (0, 1]$ (default `0.10`).
- Strictly causal prior-interval volume:
  $$V^{\text{obs}}_i = \begin{cases} \text{prior\_interval\_volume} & i = 0 \\ \text{frames}[i - 1].\text{trade\_volume\_base} & i \ge 1 \end{cases}$$
- Slice cap: $q^{\text{target}}_i = \min(Q_{\text{rem}}, \rho \cdot V^{\text{obs}}_i)$. Executed via L2 taker walk.
- *(Note: using $\rho V^{\text{obs}}_i$ is the exogenous participation cap; self-inclusive participation $\frac{\rho}{1-\rho} V^{\text{other}}$ differs by $O(\rho^2)$ for small $\rho$.)*

### 3.4 Adaptive Post-Only Pegged Maker (`simulate_adaptive_maker`)
- Parameters: `peg_offset_ticks >= 0` (default `0`), `queue_fill_prob in [0, 1]` (default `0.55`), `fallback_ioc_last_slice=True`.
- At frame $i - 1$, places a post-only order for `round_down_lot(Q_rem, lot_size)` at:
  - Buy: $P_{\text{rest}} = \min\big(\operatorname{floor\_tick}(\text{best\_bid}_{i-1} - \text{peg\_offset\_ticks}\cdot\text{tick}),\; \text{best\_ask}_{i-1} - \text{tick}\big)$
  - Sell: $P_{\text{rest}} = \max\big(\operatorname{ceil\_tick}(\text{best\_ask}_{i-1} + \text{peg\_offset\_ticks}\cdot\text{tick}),\; \text{best\_bid}_{i-1} + \text{tick}\big)$
  - Validates $P_{\text{rest}} \cdot q_{\text{rest}} \ge \text{min\_notional\_usd}$ at placement.
- Upon observing frame $i$ (interval $(t_{i-1}, t_i]$ with market volume $V_i = \text{frames}[i].\text{trade\_volume\_base}$):
  - **Crossed-through** (buy: $\text{best\_ask}_i \le P_{\text{rest}}$; sell: $\text{best\_bid}_i \ge P_{\text{rest}}$): full queue cleared; passive fill up to $\min(q_{\text{rest}}, V_i)$ if $V_i > 0$ else $q_{\text{rest}}$.
  - **Traded-through** (buy: $\text{best\_bid}_i < P_{\text{rest}} < \text{best\_ask}_i$; sell: $\text{best\_bid}_i < P_{\text{rest}} < \text{best\_ask}_i$ and $\text{best\_ask}_i > P_{\text{rest}}$): queue cleared up to $\min(q_{\text{rest}}, V_i)$ when $V_i > 0$.
  - **Touch** (buy: $\text{best\_bid}_i = P_{\text{rest}}$; sell: $\text{best\_ask}_i = P_{\text{rest}}$): partial queue-priority fill $\min(q_{\text{rest}}, \text{queue\_fill\_prob} \cdot V_i)$ when $V_i > 0$.
  - **Ran away** (buy: $\text{best\_bid}_i > P_{\text{rest}}$; sell: $\text{best\_ask}_i < P_{\text{rest}}$): $0$ fill; cancels and re-pegs on next frame.
- Fill price is strictly $P_{\text{rest}}$ (exchange limit-order guarantee), fee is `maker_fee_bp` (negative = rebate), and instantaneous adverse selection drift $s \cdot (P_{\text{rest}} - m_i) / P_{\text{rest}} \cdot 10^4$ is recorded alongside the post-trade markout curve. Notice how **organic adverse selection** emerges naturally: fills cluster when price moves through our quote, while favorable moves run away unfilled.
- If `fallback_ioc_last_slice=True` and $Q_{\text{rem}} > 0$ at the final frame $M - 1$, remaining quantity sweeps the L2 book via taker IOC (paying `taker_fee_bp`).

### 3.5 Iceberg / Reserve (`simulate_iceberg`)
- Parameters: `display_qty > 0`, optional `price_limit`, `max_slippage_bp`, `passive=False` (default aggressive visible-clip pacing; `passive=True` for resting reserve replenishment).
- Aggressive mode (`passive=False`): submits at most one visible tranche $\min(Q_{\text{rem}}, \text{display\_qty})$ per frame via L2 walk (respecting optional `price_limit`), limiting instantaneous footprint and book depth consumption.
- Passive mode (`passive=True`): rests only $\min(Q_{\text{rem}}, \text{display\_qty})$ passively at touch (capped by `price_limit`), replenishing from hidden reserve after consumption with queue-priority loss on each reload, and optional `fallback_ioc_last_slice`.

### 3.6 Cross-Venue Split SOR-TWAP (`simulate_cross_venue_sor_twap`)
- Input: `frames_by_venue: Mapping[str, Sequence[BookFrame]]`.
- Aligns slices causally over the sorted union of timestamps across venues (at timestamp $t$, only venues possessing a snapshot at $t$ are eligible; zero future peeking).
- At each slice $i$, computes TWAP target $q^{\text{target}}_i = Q_{\text{rem}} / (M - i)$ (with catch-up).
- Builds a consolidated priority list of every active venue's L2 levels ranked by **fee-adjusted marginal all-in price**:
  $$p^{\text{eff}}_{v,\ell} = \begin{cases} \operatorname{ceil\_tick}(p_{v,\ell}, \text{tick}_v) \cdot (1 + \text{taker\_fee\_bp}_v \cdot 10^{-4}) & \text{buy (ascending)} \\ \operatorname{floor\_tick}(p_{v,\ell}, \text{tick}_v) \cdot (1 - \text{taker\_fee\_bp}_v \cdot 10^{-4}) & \text{sell (descending)} \end{cases}$$
  with deterministic tie-breaking by `(venue_name, level_index)`.
- Greedily allocates $q^{\text{target}}_i$ across the best fee-adjusted levels, then runs an **iterative min-notional feasibility pass**: if any venue's provisional child allocation falls below that venue's `min_notional_usd`, the worst-marginal sub-min-notional venue is pruned for this slice and its quantity is consolidated onto remaining feasible venues before executing each venue leg via `walk_l2_book`.

---

## 4. Institutional TCA: Implementation Shortfall & Markout Curve

### 4.1 Exact Perold (1988) Implementation Shortfall Decomposition

Given parent order target $Q > 0$, decision mid $P_d > 0$, arrival mid $P_a > 0$, terminal horizon mid $P_{\text{end}} > 0$, side sign $s \in \{+1, -1\}$, and fills $\{(q_k, p_k, \text{fee\_usd}_k, m_k, \tau_k)\}_{k=1}^K$:

Let $Q_f = \sum_k q_k$, $Q_u = Q - Q_f$, fill rate $f = Q_f / Q$, execution VWAP $\bar{P} = \frac{1}{Q_f}\sum_k q_k p_k$, total signed fees $F = \sum_k \text{fee\_usd}_k$, and benchmark notional $N_d = Q \cdot P_d$.

Total Implementation Shortfall (Paper P&L minus Actual P&L, positive = worse execution / cost):
$$\text{IS}_{\$} = s \cdot Q_f (\bar{P} - P_d) + F + s \cdot Q_u (P_{\text{end}} - P_d), \qquad \text{IS}_{\text{bp}} = \frac{\text{IS}_{\$}}{N_d} \cdot 10^4$$

Exact additive decomposition in basis points of $N_d$:

1. **Decision-to-Arrival Delay:**
   $$\text{delay\_bp} = \frac{s \cdot Q \cdot (P_a - P_d)}{N_d} \cdot 10^4 = s \cdot \frac{P_a - P_d}{P_d} \cdot 10^4$$
2. **Arrival Slippage (gross):**
   $$\text{arrival\_slippage\_bp} = \frac{s \cdot \sum_{k=1}^K q_k (p_k - P_a)}{N_d} \cdot 10^4$$
   which splits identically into:
   - **Spread Cost** (positive when taker crosses half-spread; negative when passive maker earns spread):
     $$\text{spread\_cost\_bp} = \frac{\sum_{k=1}^K s \cdot q_k (\tau_k - m_k)}{N_d} \cdot 10^4$$
     where $\tau_k$ is the execution-side touch (`best_ask`/`best_bid` for taker buy/sell; passive `best_bid`/`best_ask` for maker buy/sell) and $m_k$ is fill-time mid (contributes $0$ if $\tau_k$ or $m_k$ is absent).
   - **Impact Cost** (L2 book walk depth + inter-slice market impact & price drift):
     $$\text{impact\_cost\_bp} = \text{arrival\_slippage\_bp} - \text{spread\_cost\_bp} = \frac{\sum_{k=1}^K s \cdot q_k \big((p_k - \tau_k) + (m_k - P_a)\big)}{N_d} \cdot 10^4$$
3. **Fee / Rebate Cost:**
   $$\text{fee\_rebate\_bp} = \frac{F}{N_d} \cdot 10^4$$
4. **Opportunity Cost (Unfilled Residual):**
   $$\text{opportunity\_cost\_unfilled\_bp} = \frac{s \cdot Q_u \cdot (P_{\text{end}} - P_a)}{N_d} \cdot 10^4$$

**Exact Algebraic Identities (verified to $< 10^{-9}\text{ bp}$):**
$$\text{spread\_cost\_bp} + \text{impact\_cost\_bp} \equiv \text{arrival\_slippage\_bp}$$
$$\text{delay\_bp} + \text{spread\_cost\_bp} + \text{impact\_cost\_bp} + \text{fee\_rebate\_bp} + \text{opportunity\_cost\_unfilled\_bp} \equiv \text{total\_implementation\_shortfall\_bp}$$

### 4.2 Markout Curve (Adverse Selection Profile)

Evaluated at standard horizons $h \in \{1\text{s}, 5\text{s}, 30\text{s}, 300\text{s}, 1800\text{s}\}$ (and any caller-specified horizons). For each fill $k$ at time $t_k$ and price $p_k$ with post-trade mid $m(t_k + h)$:
$$\text{markout}_k(h) = \begin{cases} \dfrac{m(t_k + h) - p_k}{p_k} \cdot 10^4 & \text{buy} \\[8pt] \dfrac{p_k - m(t_k + h)}{p_k} \cdot 10^4 & \text{sell} \end{cases}$$

**Sign interpretation:**
- $\text{markout}(h) < 0$: **adverse selection** (toxic fill — price moved against the fill immediately afterward).
- $\text{markout}(h) > 0$: **favorable / benign fill** (price moved in the fill's favor afterward).

Across multiple fills with finite $m(t_k + h)$, aggregate markout is notional-weighted:
$$\text{markout}(h) = \frac{\sum_{k} (q_k p_k) \cdot \text{markout}_k(h)}{\sum_{k} q_k p_k} = \frac{\sum_{k} s \cdot q_k \cdot (m(t_k + h) - p_k)}{\sum_{k} q_k p_k} \cdot 10^4$$
If no fill has an available future mid at horizon $h$, `markout_curve_bp[f"{h}s"]` is `None` (never `NaN`, preserving strict RFC 8259 JSON validity).

---

## 5. Verification & Acceptance Criteria

Implemented in `tests/test_tca_and_algos.py` (100% offline):
1. **Almgren-Chriss monotonicity & limits:** Higher `risk_aversion` strictly front-loads execution ($n_1/X$ rises), strictly lowers `cost_variance_usd2`, and strictly raises `expected_total_cost_usd`; $\lambda=0$ recovers exact TWAP; extreme $\lambda$ remains numerically finite; $\tilde{\eta} \le 0$ raises `ValueError`.
2. **Execution realism (all 6 algos):** Zero fills at mid; strict tick/lot divisibility; strict min-notional rejection; graceful partial fills & residual reporting on empty, thin, and crossed books; buy and sell symmetry; cross-venue SOR routes by fee-adjusted depth and outperforms single-venue TWAP when cheaper fee-adjusted liquidity exists.
3. **Causal invariance (`GROUND_TRUTH.md` §6.5):** Scrambling future frames $t' > t$ leaves VWAP (both explicit profile and online causal mode), POV (including scrambling volume at $t$), TWAP, Adaptive Maker, Iceberg, and Cross-Venue SOR-TWAP decisions and fills at $\le t$ **bit-for-bit identical**.
4. **TCA identities & markout signs:** Exact additive IS identity ($|\text{IS} - \sum \text{components}| < 10^{-9}\text{ bp}$) across full fills, partial fills, zero fills, maker rebates, and both sides; exact buy/sell markout signs on toxic (negative) vs benign (positive) fills.
5. **JSON safety:** `json.dumps(..., allow_nan=False)` and round-trip `json.loads(json.dumps(x)) == x` pass for all outputs including `almgren_chriss_schedule`, `ExecutionResult.to_dict()`, `tca_report`, and `compare_execution_algos`.
