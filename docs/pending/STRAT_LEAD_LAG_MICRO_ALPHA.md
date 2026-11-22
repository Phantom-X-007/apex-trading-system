# Cross-Exchange Price-Discovery Lead-Lag Micro-Alpha & Colocation Latency Threshold Simulator (`STRAT_LEAD_LAG_MICRO_ALPHA`)

**Status:** Pending draft specification (`docs/pending/STRAT_LEAD_LAG_MICRO_ALPHA.md`) — Edge #11. Strictly offline research & pure causal simulation (`order_path = "paper"` / simulation only). Does **not** modify `docs/HL_EDGE.md`, `apex/trials.py`, `state/`, or `data/`.
**Governing rules:** `docs/GROUND_TRUTH.md` (§0, §1, §3, §5, §6), `docs/pending/STRAT_MICROSTRUCTURE_ALPHA.md`, and `docs/pending/INTAFACED_ADAPTER_SPEC.md` (§5).

---

## 1. Motivation & Economic Thesis

Price discovery in 24/7 perpetual futures is fragmented across venues with sharply asymmetric liquidity, matching-engine cadence, and geographical infrastructure:

| Role | Example Venues | Typical Microstructure Profile |
|---|---|---|
| **Primary Leader** | Binance USD-M Perps (`taker 5.0 bp`, `maker 2.0 bp`, unverified base tier per `GROUND_TRUTH.md` §1.2) | Deepest L1/L5 order flow, tightest spreads, highest informed-flow share |
| **Follower / Target Venues** | Hyperliquid (`perp taker 4.5 bp / maker 1.5 bp`; HIP-3 growth `0.9 / 0.3 bp`), Bybit (`5.5 / 2.0 bp`), OKX (`5.0 / 2.0 bp`), **Intafaced House MM** (`0.0 bp` internal maker / `4.5 bp` external hedge), Tier-2 CCXT venues | Finite propagation & repricing lag $\delta^* \in [15, 250]\text{ ms}$ during aggressive sweeps and volatility bursts |

When an informed sweep reprices the leader venue by $\Delta P_L$ while a follower venue's L2 book lags by $\delta^*$ milliseconds, two distinct economic opportunities arise — with completely different latency and fee economics:

1. **Aggressive Cross-Exchange Lead-Lag Taker Micro-Alpha:**
   - Crossing the follower's stale touch (paying spread + L2 depth impact + entry taker fee + exit spread/impact + exit taker fee) is **only** positive-EV if our total signal-to-match latency stays strictly below the venue's **Breakeven Latency Threshold (`max_viable_rtt_ms`)**.
   - On Hyperliquid perps (`4.5 bp` taker per side = `9.0 bp` round-trip fee before spread), naive backtests that fill at decision-time quotes or mid prices invent illusory Sharpe ratios. Measuring the true **Colocation Latency Frontier** separates **Tokyo VPS colocation (`~5–15 ms` RTT)** from a **residential PC (`~120–250 ms` RTT, e.g. Bali)** quantitatively before spending a single dollar on infrastructure or capital.
2. **Defensive Maker Lead-Lag Quote-Pull (Intafaced House MM & Passive Execution):**
   - Even when round-trip taker fees make aggressive lead-lag unprofitable at a given latency or asset tier, the *exact same* causal leader dislocation is a lethal **adverse-selection early-warning signal** for resting market-making quotes.
   - Because Intafaced House MM pays `0.0 bp` maker fee internally and earns half-spreads of `2–5 bp`, pulling or skewing the vulnerable quote side (pull `ASK` when Binance jumps up; pull `BID` when Binance drops down) at half the taker threshold avoids toxic pick-offs before external arbitrageurs sweep the book.

---

## 2. Clock Domains, Causal Integrity & Replay Hygiene (`docs/GROUND_TRUTH.md` §0.2, §6.1)

Every market event (`TickEvent`, `BookSnapshot`) carries **two explicit, never-mixed UTC millisecond timestamps**:

| Field | Clock Domain | Meaning & Governance |
|---|---|---|
| `event_ms` | Exchange event timestamp (epoch UTC ms) | Governs true matching-engine state at order arrival (`book.event_ms <= arrival_ms`), quote staleness (`now_recv_ms - event_ms`), and exchange-time Hayashi-Yoshida lead-lag |
| `recv_ms` | Local reception timestamp (epoch UTC ms) | Governs strict causal availability at decision time (`event.recv_ms <= now_recv_ms`). Any event with `recv_ms > now_recv_ms` is **completely invisible** to the signal function |

### Hard Causal & Data Hygiene Rules

1. **Strict Causal Masking:** At any decision instant `now_recv_ms`, only leader events with `recv_ms <= now_recv_ms` and follower books with `recv_ms <= now_recv_ms` may be read.
2. **Tight Microstructure Freshness Guard (`max_quote_age_ms`, default `500.0 ms`):**
   $$\text{age}(e, t) = \max(t - e.\text{event\_ms},\; t - e.\text{recv\_ms}).$$
   If either the latest causal leader tick or the follower book has $\text{age} > \text{max\_quote\_age\_ms}$, aggressive taker signals are forced to `FLAT` (`valid = False`, `is_stale = True`) and the defensive maker signal fails safe to `maker_quote_pull = True`, `pull_side = "BOTH"`.
3. **WebSocket Replay Deduplication (`GROUND_TRUTH.md` §3):** Non-`None` trade IDs (`tid`) are deduplicated causally in arrival order so reconnect replays (~3.7% on Hyperliquid tape) never distort Hayashi-Yoshida covariance or trigger duplicate signals.
4. **Book Integrity:** Snapshots with empty sides, non-finite values, non-positive prices/sizes, or locked/crossed touches (`best_bid >= best_ask`) are rejected.

---

## 3. Exact Mathematical Specification

### 3.1 Asynchronous Lead-Lag Measurement: Hayashi-Yoshida Cross-Covariance Estimator (`hayashi_yoshida_lag_profile`)

Synchronous resampling (e.g., 100ms or 1s bars) on irregular crypto tick streams induces severe **Epps-effect downward bias** and distorts sub-second lead-lag peaks whenever inter-trade arrival intervals vary asynchronously across venues.

Following Hayashi & Yoshida (2005) and Hoffmann, Rosenbaum & Yoshida (2013), let:
- Leader price observations be strictly ordered at distinct timestamps $t_0^X < t_1^X < \dots < t_{n_X}^X$ (coalescing multiple prints inside the same millisecond to the terminal tick price so every interval length is strictly positive), with log-returns:
  $$r_i^X = \ln\!\left(\frac{P_{t_i^X}^X}{P_{t_{i-1}^X}^X}\right) \quad \text{on half-open interval } I_i = (t_{i-1}^X,\; t_i^X], \quad i = 1, \dots, n_X.$$
- Follower price observations be $t_0^Y < t_1^Y < \dots < t_{n_Y}^Y$ with log-returns:
  $$r_j^Y = \ln\!\left(\frac{P_{t_j^Y}^Y}{P_{t_{j-1}^Y}^Y}\right) \quad \text{on } J_j = (t_{j-1}^Y,\; t_j^Y], \quad j = 1, \dots, n_Y.$$

#### Sign Convention for Lag $\delta$ (`lag_ms`)
**Positive $\delta > 0$ means Leader $X$ leads Follower $Y$ by $\delta\text{ ms}$** (i.e., a shock in $X$ at time $t$ appears in $Y$ at time $t + \delta$).

Shifting each leader interval forward by $\delta$ gives $I_i + \delta = (t_{i-1}^X + \delta,\; t_i^X + \delta]$. Two half-open intervals $(a, b]$ and $(c, d]$ overlap if and only if $\max(a, c) < \min(b, d) \iff a < d \text{ and } c < b$.

#### Exact Lag-$\delta$ Cross-Covariance and Cross-Correlation
$$U(\delta) = \sum_{i=1}^{n_X} \sum_{j=1}^{n_Y} r_i^X \, r_j^Y \, \mathbf{1}\!\left\{\,(I_i + \delta) \cap J_j \neq \emptyset\,\right\},$$
$$V_X = \sum_{i=1}^{n_X} (r_i^X)^2, \qquad V_Y = \sum_{j=1}^{n_Y} (r_j^Y)^2, \qquad \rho_{\text{HY}}^{\text{raw}}(\delta) = \frac{U(\delta)}{\sqrt{V_X \, V_Y}}, \qquad \rho_{\text{HY}}(\delta) = \operatorname{clip}\!\left(\rho_{\text{HY}}^{\text{raw}}(\delta),\; -1,\; +1\right).$$

**Exact $O(n_X \log n_Y)$ Evaluation:** Because $t_j^Y$ is strictly increasing, the follower intervals overlapping $(a_i, b_i] = (t_{i-1}^X + \delta, t_i^X + \delta]$ form a contiguous index range $[j_{\text{start}}(i),\; j_{\text{end}}(i))$ found by binary search (`searchsorted`), and $\sum_{j} r_j^Y$ is evaluated in $O(1)$ per $i$ via prefix sums of $r^Y$. This is algebraically identical to the $O(n_X n_Y)$ double sum with zero synchronous-binning approximation.

#### Peak Lag, Direction & HRY Lead-Lag Ratio (LLR)
Over a candidate lag grid $\mathcal{G}$ (default `(-500, -200, -100, -50, 0, 50, 100, 200, 500)` ms):
$$\hat{\delta}^* = \arg\max_{\delta \in \mathcal{G}} |U(\delta)| \quad (\text{ties broken toward smallest } |\delta|),$$
$$\text{LLR} = \frac{S_+}{S_-}, \qquad S_+ = \sum_{\delta \in \mathcal{G},\, \delta > 0} U(\delta)^2, \qquad S_- = \sum_{\delta \in \mathcal{G},\, \delta < 0} U(\delta)^2, \qquad \text{leader\_hy\_share} = \frac{S_+}{S_+ + S_-} \in [0, 1].$$

Direction classification (given `peak_corr >= direction_corr_floor`, default `0.05`, and sufficient overlapping pairs):
- $\hat{\delta}^* > 0 \implies$ `"LEADER_LEADS"`
- $\hat{\delta}^* < 0 \implies$ `"FOLLOWER_LEADS"`
- $\hat{\delta}^* = 0 \implies$ `"SYNCHRONOUS"`
- Otherwise $\implies$ `"INCONCLUSIVE"`.

---

### 3.2 Hasbrouck-Style Price-Discovery Share (`compute_price_discovery_share`)

To quantify what fraction of permanent fundamental price variance originates on the leader venue versus the follower venue, we estimate a bivariate **Vector Error Correction Model (VECM)** on causally resampled (previous-tick interpolation, zero lookahead) log-prices $p_t = (p_{1,t}, p_{2,t})^\top$ at step `grid_ms` (default `100 ms`).

Since both venues trade the same underlying asset with cointegrating vector $\beta = (1, -1)^\top$, the error-correction spread is $z_{t-1} = p_{1,t-1} - p_{2,t-1}$:
$$\Delta p_t = c + \alpha \, z_{t-1} + \sum_{k=1}^{K} \Gamma_k \, \Delta p_{t-k} + \varepsilon_t, \qquad \Omega = \operatorname{Cov}(\varepsilon_t) = \begin{pmatrix} \sigma_1^2 & \rho \sigma_1 \sigma_2 \\ \rho \sigma_1 \sigma_2 & \sigma_2^2 \end{pmatrix},$$
where the constant vector $c$ absorbs any persistent steady-state cross-venue basis offset.

1. **Gonzalo-Granger (1995) Component Share (CS):**
   The orthogonal complement of $\alpha = (\alpha_1, \alpha_2)^\top$ is $\alpha_\perp = (\alpha_2, -\alpha_1)^\top$. Normalized permanent-factor weights:
   $$\psi = (\psi_1, \psi_2)^\top = \frac{1}{\alpha_2 - \alpha_1} \begin{pmatrix} \alpha_2 \\ -\alpha_1 \end{pmatrix}, \qquad \psi_1 + \psi_2 = 1.$$
   When Venue 1 is the pure price-discovery leader ($\alpha_1 = 0$, $\alpha_2 > 0$: Venue 2 adjusts to Venue 1 while Venue 1 ignores Venue 2), $\psi_1 = 1, \psi_2 = 0$.
2. **Hasbrouck (1995) Information Share (IS) Bounds & Midpoint (Baillie et al., 2002):**
   With permanent-factor innovation variance $v = \psi^\top \Omega \psi = \psi_1^2 \sigma_1^2 + 2\rho \psi_1 \psi_2 \sigma_1 \sigma_2 + \psi_2^2 \sigma_2^2$, closed-form Cholesky factorizations under orderings $(1, 2)$ and $(2, 1)$ yield exact non-singular bounds even when one venue has zero idiosyncratic innovation variance:
   $$\text{IS}_1^{\text{upper}} = \frac{(\psi_1 \sigma_1 + \psi_2 \rho \sigma_2)^2}{v}, \qquad \text{IS}_1^{\text{lower}} = \frac{\psi_1^2 \sigma_1^2 (1 - \rho^2)}{v},$$
   $$\text{IS}_2^{\text{upper}} = \frac{(\psi_2 \sigma_2 + \psi_1 \rho \sigma_1)^2}{v}, \qquad \text{IS}_2^{\text{lower}} = \frac{\psi_2^2 \sigma_2^2 (1 - \rho^2)}{v},$$
   $$\text{IS}_1^{\text{mid}} = \frac{\text{IS}_1^{\text{lower}} + \text{IS}_1^{\text{upper}}}{2}, \qquad \text{IS}_2^{\text{mid}} = 1 - \text{IS}_1^{\text{mid}} \in [0, 1].$$

---

### 3.3 Strictly Causal Lead-Lag Signal & Defensive Maker Quote-Pull (`detect_lead_lag_signal_causal`)

At decision reception time $t = \text{now\_recv\_ms}$:

1. Filter `leader_events` strictly to $\mathcal{E}_{\le t} = \{e : e.\text{recv\_ms} \le t\}$ (valid finite positive prices, `tid`-deduplicated). Let $P_L(t)$ be the latest causal leader price.
2. Validate `follower_book` ($B_F < A_F$, finite positive prices/sizes, `follower_book.recv_ms <= t`) and check both venues satisfy $\text{age} \le \text{max\_quote\_age\_ms}$. Let $M_F = \frac{1}{2}(B_F + A_F)$.
3. Compute basis-adjusted implied follower fair price (default `basis_offset_bp = 0.0`):
   $$P_F^{\text{implied}}(t) = P_L(t) \cdot \left(1 - \frac{\hat{b}_t}{10^4}\right).$$
4. **Mid dislocation and opposing-touch executable edge (bps):**
   $$\Delta_{\text{mid,bp}} = \frac{P_F^{\text{implied}} - M_F}{M_F} \cdot 10^4,$$
   $$\Delta_{\text{long,bp}} = \frac{P_F^{\text{implied}} - A_F}{A_F} \cdot 10^4, \qquad \Delta_{\text{short,bp}} = \frac{B_F - P_F^{\text{implied}}}{B_F} \cdot 10^4.$$
5. **Taker Directional Decision (never fires inside an uncrossable wide spread):**
   - `LONG_FOLLOWER` if $\Delta_{\text{mid,bp}} \ge \theta_{\text{bp}}$ and (if `require_cross_touch` is True) $\Delta_{\text{long,bp}} > 0$.
   - `SHORT_FOLLOWER` if $\Delta_{\text{mid,bp}} \le -\theta_{\text{bp}}$ and (if `require_cross_touch` is True) $\Delta_{\text{short,bp}} > 0$.
   - `FLAT` otherwise.
6. **Defensive Maker Lead-Lag Quote-Pull Signal (for Intafaced House MM & Passive Makers):**
   Let $\theta_{\text{pull}} = \text{maker\_pull\_threshold\_bp}$ (defaults to $0.5 \cdot \theta_{\text{bp}}$, e.g. `4.0 bp` when $\theta_{\text{bp}} = 8.0\text{ bp}$), and let $\Delta_{\text{imp,bp}}$ be the causal leader impulse over `leader_window_ms`:
   - Invalid or stale leader/follower data $\implies$ `maker_quote_pull = True`, `pull_side = "BOTH"` (fail-safe halt).
   - $|\Delta_{\text{mid,bp}}| \ge 2 \theta_{\text{bp}}$ $\implies$ `maker_quote_pull = True`, `pull_side = "BOTH"` (extreme shock — pull entire book).
   - $\Delta_{\text{mid,bp}} \ge \theta_{\text{pull}}$ (or $\Delta_{\text{imp,bp}} \ge \theta_{\text{pull}}$ and $\Delta_{\text{mid,bp}} > 0$) $\implies$ `maker_quote_pull = True`, `pull_side = "ASK"` (resting asks are toxic pick-off targets; skew reservation price upward by $+\Delta_{\text{mid,bp}}$).
   - $\Delta_{\text{mid,bp}} \le -\theta_{\text{pull}}$ (or $\Delta_{\text{imp,bp}} \le -\theta_{\text{pull}}$ and $\Delta_{\text{mid,bp}} < 0$) $\implies$ `maker_quote_pull = True`, `pull_side = "BID"` (resting bids are toxic pick-off targets; skew reservation price downward by $\Delta_{\text{mid,bp}}$).
   - Otherwise $\implies$ `maker_quote_pull = False`, `pull_side = "NONE"`, `recommended_spread_mult = 1.0`.

---

### 3.4 Colocation Latency Frontier Simulator (`simulate_latency_frontier`)

Every simulated trade models the full physical latency chain and executes strictly against the follower matching engine's actual L2 orderbook at order arrival — **never** at decision-time prices and **never** at mid.

#### Exact Latency Decomposition
For a triggering leader tick arriving at the strategy with incremental market-data delay `md_delay_ms` (default `0.0 ms` when `recv_ms` on the tape already reflects arrival time; optionally coupled with `0.5 * rtt_ms` via `couple_md_delay_to_rtt=True`):
$$t_{\text{decision}} = e.\text{recv\_ms} + \text{md\_delay\_ms},$$
$$t_{\text{arrival}}^{\text{entry}} = t_{\text{decision}} + \frac{\text{rtt\_ms}}{2} + \text{match\_ms}.$$

When `md_delay_ms = 0` and `match_ms = 0`, this reduces identically to $t_{\text{arrival}}^{\text{entry}} = \text{decision\_recv\_ms} + \text{rtt\_ms} / 2$.

#### Realistic L2 Orderbook Depth-Walk Execution (`walk_l2_book`)
1. **Entry Order (IOC Limit, `GROUND_TRUTH.md` §1.1):**
   - Anchor IOC limit price to decision-time opposing touch with band `max_slippage_bp` (default `50.0 bp = 0.5%`, matching APEX's `MAX_SLIPPAGE = "0.005"`):
     - Buy: $P_{\lim} = A_F(t_{\text{decision}}) \cdot (1 + \text{max\_slippage\_bp} / 10^4)$.
     - Sell: $P_{\lim} = B_F(t_{\text{decision}}) \cdot (1 - \text{max\_slippage\_bp} / 10^4)$.
   - Look up the **actual follower L2 book standing on the matching engine at `book.event_ms <= t_arrival_entry`**.
   - Walk ask levels ascending (for Buy) or bid levels descending (for Sell) up to `trade_usd`, skipping any level breaching $P_{\lim}$ (`iocCancelRejected` if 0 filled; partial fill if depth within $P_{\lim}$ is below `trade_usd`; rejected if filled notional `< MIN_ORDER_USD = $10`).
   - Charge exact entry taker fee: $F_{\text{entry}} = N_{\text{fill}} \cdot (f_{\text{taker}} / 10^4)$ where $N_{\text{fill}} = Q_{\text{fill}} \cdot P_{\text{entry}}^{\text{vwap}}$.
2. **Exit Order (Opposing L2 Book Walk after `hold_ms`):**
   - Exit decision at $t_{\text{exit\_dec}} = t_{\text{arrival}}^{\text{entry}} + \text{hold\_ms}$, arriving at the matching engine at:
     $$t_{\text{arrival}}^{\text{exit}} = t_{\text{exit\_dec}} + \frac{\text{rtt\_ms}}{2} + \text{match\_ms}.$$
   - Walk the opposing side of the standing follower L2 book at `book.event_ms <= t_arrival_exit` for exact quantity $Q_{\text{fill}}$ (hitting bids for a long exit; lifting asks for a short exit). If book depth is thinner than $Q_{\text{fill}}$, remaining quantity is penalized at worst visible level plus `thin_book_penalty_bp` (default `10.0 bp`).
   - Charge exact exit taker fee: $F_{\text{exit}} = Q_{\text{fill}} \cdot P_{\text{exit}}^{\text{vwap}} \cdot (f_{\text{exit}} / 10^4)$.
3. **Exact Net Trade PnL:**
   $$\text{gross\_pnl\_usd} = s \cdot Q_{\text{fill}} \cdot \left(P_{\text{exit}}^{\text{vwap}} - P_{\text{entry}}^{\text{vwap}}\right), \qquad \text{net\_pnl\_usd} = \text{gross\_pnl\_usd} - F_{\text{entry}} - F_{\text{exit}}.$$

#### Breakeven Latency Threshold (`max_viable_rtt_ms`) & Infrastructure Classification
Across the sorted RTT grid $r_1 < r_2 < \dots < r_m$ (default `(2, 10, 25, 50, 100, 200)` ms) with total net PnL $\pi_1, \dots, \pi_m$:
- If $\pi_k \le 0$ for all $k$: `max_viable_rtt_ms = 0.0` (`"unviable_after_fees"`).
- If $\pi_k > 0$ for all $k$: `max_viable_rtt_ms = float(r_m)` (`breakeven_capped_at_grid_max = True`).
- Otherwise, at the first zero-crossing $(r_k, \pi_k > 0) \to (r_{k+1}, \pi_{k+1} \le 0)$:
  $$\text{max\_viable\_rtt\_ms} = r_k + (r_{k+1} - r_k) \cdot \frac{\pi_k}{\pi_k - \pi_{k+1}}.$$

| `max_viable_rtt_ms` Band | Infrastructure Verdict | Operational Meaning |
|---|---|---|
| `0.0 ms` | `"unviable_after_fees"` | Do not run taker lead-lag; use signal strictly for defensive maker quote-pull |
| `(0, 25] ms` | `"colocation_only_tokyo_vps"` | Requires Tokyo VPS colocation (`~5–15 ms` RTT); residential PC (`120–250 ms`) is guaranteed negative-EV |
| `(25, 120] ms` | `"regional_vps_required"` | Requires low-latency regional VPS; residential PC (`120–250 ms`) fails after fees and spread |
| `> 120 ms` | `"viable_at_high_latency"` | Slow/Tier-2 follower venue repricing; verify liquidity depth and adverse selection on live tape |

---

## 4. Research Discipline, Controls & Verification Gates (`docs/GROUND_TRUTH.md` §5–§6)

Before any promotion beyond offline simulation:
1. **Registration:** Merge this specification into `docs/HL_EDGE.md` (single cluster, updating `REGISTRY_TRIALS`) before opening any recorded real-tape holdout.
2. **Offline Unit & Causality Gates (verified in `tests/test_lead_lag_micro_alpha.py`):**
   - Exact algebraic equivalence between fast $O(n_X \log n_Y)$ Hayashi-Yoshida and naive $O(n_X n_Y)$ double sum on irregular timestamps.
   - Synthetic `100 ms` irregular-timestamp lead-lag recovery (`peak_lag_ms == 100`, `LEADER_LEADS`), reverse `-100 ms` (`FOLLOWER_LEADS`), and synchronous `0 ms` (`SYNCHRONOUS`).
   - Hasbrouck Information Share & Gonzalo-Granger Component Share recovery (`> 0.85` share for true price-discovery leader).
   - Strict monotonic PnL decay across the latency frontier (`2 ms > 25 ms > 200 ms`), proving colocation succeeds where residential latency fails.
   - Proof that simulator **never** fills at decision-time price and **never** fills at mid (L2 depth-walk + arrival-time book lookup + IOC slippage rejection + `$10` min order + partial fills).
   - Intafaced House MM defensive maker quote-pull alert verification (`ASK` pull on leader surge, `BID` pull on leader crash, `BOTH` pull on stale/extreme shock).
   - **Mandatory `GROUND_TRUTH.md` §6.5 lookahead shuffling test:** bit-for-bit invariance of all decisions `<= t0` (and trades completing `<= t0`) when all future ticks and books strictly `> t0` are scrambled, plus scrambled-pairing null control.
   - Strict JSON safety (`json.dumps(..., allow_nan=False)`) across all public outputs.
   - AST static safety audit: pure Python stdlib + numpy only; zero network, disk I/O, wallet, key, or signing imports or tokens.
3. **Real-Tape Out-of-Sample Bar (subsequent registered study):**
   - Recorded synchronized Binance + Hyperliquid/Bybit/OKX tick and L2 tape with explicit `event_ms` and `recv_ms` stamps.
   - Purged walk-forward validation, Deflated Sharpe (`DSR > 0.90` at firm `REGISTRY_TRIALS`), PBO via CSCV (`GROUND_TRUTH.md` §5, §6.3), and double-cost stress check.
   - Passing offline gates never authorizes live capital, VPS deployment, or order routing without explicit owner approval (`AGENTS.md`).
