# Orderbook Microprice, Causal Kyle's Lambda, Multi-Level OFI & FIFO Queue-Position Maker Alpha (`STRAT_ORDERBOOK_MICROPRICE_ALPHA`)

**Status:** Pending draft specification (`docs/pending/STRAT_ORDERBOOK_MICROPRICE_ALPHA.md`). Strictly offline, deterministic, pure `stdlib + numpy` research and signal engine (`order_path = "none"` / paper simulation only). Does **not** modify `docs/HL_EDGE.md`, `apex/trials.py`, `state/`, or `data/`.
**Governing rules:** `docs/GROUND_TRUTH.md` (§0, §1.1, §2, §5, §6) and `apex/micro/features.py`.
**Target consumers:** APEX Intafaced House Market-Making, Hyperliquid Perp & HIP-3 Maker Execution, and Tokyo Colocation Desk passive quoting engines.

---

## 1. Motivation & Design Objective

Naive passive touch-quoting earns the half-spread on uninformed two-sided retail flow but suffers acute negative convexity (adverse selection) when informed flow sweeps the order book:

1. **Mid-price is a biased short-horizon fair-value estimate.** When L1 bid depth vastly exceeds L1 ask depth, the true conditional expected next mid-price lies well above the mid. Worse, static volume-weighted mid-price assumes a one-step linear relationship and cannot distinguish *persistent continuation* (sweeps followed by replenishment in the same direction) from *spoofing / mean-reversion* (fleeting imbalance that cancels without moving the mid).
2. **Liquidity and price impact are non-stationary.** During thin-book shocks or informed cascades, Kyle's permanent price-impact slope $\lambda_t$ jumps by 3x–10x; quoting static spreads at touch turns sharply negative EV.
3. **Top-of-book L1 hides deeper queue pressure.** Additions and cancellations across levels L2–L5 precede L1 price breaks; exponentially depth-weighted Multi-Level OFI (ML-OFI) captures emerging queue pressure causally.
4. **Touch priority vs. adverse selection is an explicit optimization problem.** Posting at offset $k = 0$ ticks maximizes FIFO fill probability but absorbs maximum toxic pick-off; stepping back to $k \in \{1, 2, 3, 4, 5\}$ ticks lowers fill probability while adding $+k \cdot \delta_{\text{tick}}$ price cushion and shedding latency-arbitrage sniping; pulling the quote entirely (`PULL_QUOTE`) prevents guaranteed losses whenever adverse selection plus maker fees exceed achievable spread capture.

This specification defines a four-pillar, strictly causal L2 microstructure alpha and optimal passive maker-offset engine in `apex/micro/orderbook_microprice_alpha.py`.

---

## 2. Clock Domains, Book Integrity & Venue Rules (`GROUND_TRUTH.md` §0.2, §1.1, §2, §6)

### 2.1 Clock Separation & Causal Availability
Every `L2OrderBookTick` explicitly separates exchange time from arrival time:

| Field | Domain | Causal Rule |
|---|---|---|
| `event_ms` | Exchange event timestamp (naive UTC epoch ms) | Measures quote age and markout horizons (`+1000 ms`, `+5000 ms`) |
| `recv_ms` | Local arrival timestamp (naive UTC epoch ms; defaults to `event_ms` in historical replay) | Effective causal availability is $t_{\text{avail}} = \max(\text{event\_ms}, \text{recv\_ms})$. Any quote arriving stale (`recv_ms - event_ms > max_age_ms`, default `30_000 ms` per `MAX_BBO_AGE_MS` in `GROUND_TRUTH.md` §6.1) or out-of-order ($t_{\text{avail}} < t_{\text{avail}}^{\text{prev}}$) is flagged `valid = False, is_stale = True`, excluded from state updates, and forces `PULL_QUOTE`. |

### 2.2 Book Validity & Replay Deduplication
- **Integrity:** Both `bids` and `asks` must be non-empty, strictly finite, strictly positive prices, non-negative sizes, strictly uncrossed ($0 < P_b < P_a$), with bids strictly descending and asks strictly ascending. Invalid ticks never emit NaN/Inf and never corrupt rolling estimators.
- **Reconnect replay deduplication (`GROUND_TRUTH.md` §3):** Recorded Hyperliquid trade streams contain ~3.7% reconnect replays with duplicate `tid`. The causal maker simulator tracks seen non-`None` trade IDs (`tid`) and ignores duplicate trade prints so replays cannot double-fill resting orders or distort queue drainage.

### 2.3 Venue Fee, Tick & Minimum Notional Rules (`GROUND_TRUTH.md` §1.1)
- **Hyperliquid base-tier perp maker fee (default):** `maker_fee_bp = 1.5 bp` (taker `4.5 bp`; HIP-3 growth mode maker `0.3 bp`, Intafaced House MM `0.0 bp`; rebates represented by `maker_fee_bp < 0.0`). Fees accrue **strictly upon fill**, never on unfilled or cancelled quotes.
- **Hyperliquid 5-significant-figure tick rule:** When `tick.tick_size` is not explicitly specified,
  $$\delta_{\text{tick}}(p) = 10^{\lfloor \log_{10}(p) \rfloor - 4}.$$
- **Post-only ALO rounding invariant (`GROUND_TRUTH.md` §0.2):**
  - Passive bid quantized downward and strictly clamped below opposing best ask:
    $$P_{\text{bid}}(k) = \min\!\left(\left\lfloor \frac{P_b - k \cdot \delta_{\text{tick}}}{\delta_{\text{tick}}} \right\rfloor \delta_{\text{tick}},\; P_a - \delta_{\text{tick}}\right) < P_a.$$
  - Passive ask quantized upward and strictly clamped above opposing best bid:
    $$P_{\text{ask}}(k) = \max\!\left(\left\lceil \frac{P_a + k \cdot \delta_{\text{tick}}}{\delta_{\text{tick}}} \right\rceil \delta_{\text{tick}},\; P_b + \delta_{\text{tick}}\right) > P_b.$$
- **Minimum order notional:** Default `min_order_usd = 10.0` (`MIN_ORDER_USD`, `GROUND_TRUTH.md` §1.1). Opening quotes below `$10` notional are rejected (`rejected_orders += 1`); reduce-only full-inventory closes are permitted below the minimum per venue rules.

---

## 3. Formal Mathematical Specification

### 3.1 Stoikov (2018) Volume-Imbalance & Causal Markov Microprice

#### First-Order Weighted Mid-Price (`compute_weighted_mid_and_imbalance`)
Given valid L1 bid $(P_b, V_b)$ and ask $(P_a, V_a)$ with mid-price $P_{\text{mid}} = \frac{1}{2}(P_b + P_a)$ and spread $S = P_a - P_b > 0$:

$$I = \begin{cases}
\dfrac{V_b - V_a}{V_b + V_a} \in [-1, +1] & \text{if } V_b + V_a > 0 \\
0 & \text{if } V_b + V_a = 0,
\end{cases}$$

$$P_{\text{wm}} = \begin{cases}
\dfrac{V_a P_b + V_b P_a}{V_a + V_b} = P_{\text{mid}} + \dfrac{S}{2} \cdot I & \text{if } V_a + V_b > 0 \\
P_{\text{mid}} & \text{if } V_a + V_b = 0.
\end{cases}$$

Exact boundary identities:
- $I = +1$ ($V_b > 0, V_a = 0$) $\implies P_{\text{wm}} = P_a$ (`best_ask`).
- $I = -1$ ($V_b = 0, V_a > 0$) $\implies P_{\text{wm}} = P_b$ (`best_bid`).
- $I = 0$ ($V_b = V_a$) $\implies P_{\text{wm}} = P_{\text{mid}}$ (`mid`).

#### Causal Multi-State Markov Continuation Microprice (`estimate_markov_microprice_causal`)
Following Stoikov (2018), define the microprice as the multi-step expected future mid-price conditioned on current mid, imbalance, and spread:
$$P_{\text{micro}, t} = P_{\text{mid}, t} + g_t(I_t, S_t), \qquad g_t(I_t, S_t) = S_t \cdot g_{\text{norm}, t}(I_t, S_t).$$

Working in **spread-normalized units** $\tilde{\Delta}_\tau = (P_{\text{mid},\tau} - P_{\text{mid},\tau-1}) / S_{\tau-1}$ makes the Markov estimator invariant to nominal asset price level.

1. **Discrete State Space:** $X_t = (b(I_t),\, s(S_t)) \in \{0,\dots,B-1\} \times \{0,\dots,K_S-1\}$ ($N = B \cdot K_S$ states, default $B = 5$ imbalance bins with bin midpoints $\bar{I}_b = -1 + \frac{2b+1}{B}$, $K_S = 3$ spread regimes: tight $\le 1.5$ ticks, normal $\le 3.5$ ticks, wide $> 3.5$ ticks). Imbalance binning enforces exact antisymmetry $b(-I) = B - 1 - b(I)$ across all $I \in [-1, +1]$.
2. **Strictly Causal Transition Updating:** At tick $t$, only transitions $(X_{\tau-1} \to X_\tau, \tilde{\Delta}_\tau)$ with $\tau \le t$ are incorporated (expanding counts with optional exponential forgetting factor $\beta \in (0, 1]$ or rolling window). Transitions are split into:
   - **Non-jump transitions** ($|\tilde{\Delta}_\tau| \le \varepsilon_{\text{mid}}$): accumulated into transient count matrix $C^{(Q)}_{i,j}$.
   - **Mid-jump transitions** ($|\tilde{\Delta}_\tau| > \varepsilon_{\text{mid}}$): accumulated into jump count matrix $C^{(R)}_{i,j}$ and jump sum vector $J_i = \sum \tilde{\Delta}_\tau$.
   - When `symmetrize = True` (Stoikov 2018 §2.3), each transition $(b, s) \to (b', s')$ with $\tilde{\Delta}$ is paired at equal half-weight with its mirrored transition $(B-1-b, s) \to (B-1-b', s')$ with $-\tilde{\Delta}$, guaranteeing $g_{\text{norm}}(-I, S) = -g_{\text{norm}}(I, S)$ and exact $g_{\text{norm}}(0, S) = 0$ for odd $B$.
3. **Bayesian Weighted-Mid Prior & Guaranteed Invertibility:** With prior strength $\kappa_0 > 0$ (default `5.0`), each state $i = (b, s)$ carries prior self-loop mass $0.5 \kappa_0$ in $Q$, prior jump mass $0.5 \kappa_0$ into the balanced center bin(s) in $R$, and prior jump sum $0.25 \kappa_0 \bar{I}_b$:
   $$Q_{i,j} = \frac{C^{(Q)}_{i,j} + 0.5\kappa_0 \mathbf{1}_{i=j}}{N_i + \kappa_0}, \qquad R_{i,j} = \frac{C^{(R)}_{i,j} + 0.5\kappa_0 \pi^{\text{center}}_{i,j}}{N_i + \kappa_0}, \qquad b_i = \frac{J_i + 0.25\kappa_0 \bar{I}_b}{N_i + \kappa_0},$$
   with spectral cap $\sum_j Q_{i,j} \le q_{\max}$ (default `0.98`). This mathematically guarantees $(I - Q)$ is strictly diagonally dominant and nonsingular on every tick.
4. **Multi-Jump Continuation Recursion (Stoikov 2018 Thm. 1–2):**
   $$g^{(1)} = (I - Q)^{-1} \mathbf{b}, \qquad B = (I - Q)^{-1} R, \qquad g_{\text{state}} = \sum_{m=0}^{M-1} (\gamma_{\text{cont}} B)^m g^{(1)}$$
   (default $M = 3$, $\gamma_{\text{cont}} = 0.5$). At $t = 0$ ($N_i = 0$), this reduces identically to $g_{\text{state}}(b, s) = 0.5 \bar{I}_b$. Adding the continuous intra-bin term $0.5(I_t - \bar{I}_b)$ gives:
   $$g_{\text{norm}, t}(I_t, S_t) = g_{\text{state}}(b(I_t), s(S_t)) + \frac{1}{2}\left(I_t - \bar{I}_{b(I_t)}\right).$$
5. **Touch-Boundary Policy:**
   $$P_{\text{micro}, t}^{\text{raw}} = P_{\text{mid}, t} + S_t \cdot g_{\text{norm}, t}(I_t, S_t), \qquad \text{crossed\_touch}_t = \mathbf{1}\!\left(P_{\text{micro}, t}^{\text{raw}} < P_{b,t} \;\lor\; P_{\text{micro}, t}^{\text{raw}} > P_{a,t}\right).$$
   When `clip_to_touch = True` (default), $P_{\text{micro}, t} = \operatorname{clip}(P_{\text{micro}, t}^{\text{raw}}, P_{b,t}, P_{a,t})$, keeping $P_{\text{micro}, t} \in [P_{b,t}, P_{a,t}]$ while preserving `markov_microprice_raw` and `crossed_touch` for extreme-imbalance diagnostics. Microprice edge in bps:
   $$\Delta_{\text{micro,bp}, t} = \frac{P_{\text{micro}, t} - P_{\text{mid}, t}}{P_{\text{mid}, t}} \cdot 10^4.$$

---

### 3.2 Causal Rolling Kyle's $\lambda$ (`compute_kyles_lambda_causal`)

Kyle (1985) permanent price-impact regression over strictly causal observations $\mathcal{W}_t = \{\max(0, t - W + 1), \dots, t\}$ (default $W = 50$):

$$\Delta P_\tau = \alpha_t + \lambda_t \cdot V_\tau^{\text{signed}} + \varepsilon_\tau, \qquad \tau \in \mathcal{W}_t,$$

where $V_\tau^{\text{signed}}$ is signed aggressive base volume ($>0$ buyer-initiated, $<0$ seller-initiated) and $\Delta P_\tau$ is the contemporaneous price change.

- **OLS mode (default, `ewma_halflife = None`):**
  $$\hat{\lambda}_t = \frac{\sum_{\tau \in \mathcal{W}_t} (x_\tau - \bar{x}_t)(y_\tau - \bar{y}_t)}{\sum_{\tau \in \mathcal{W}_t} (x_\tau - \bar{x}_t)^2}, \qquad \hat{\alpha}_t = \bar{y}_t - \hat{\lambda}_t \bar{x}_t,$$
  with residual variance $s_t^2 = \frac{1}{n_t - 2} \sum_{\tau \in \mathcal{W}_t} (y_\tau - \hat{\alpha}_t - \hat{\lambda}_t x_\tau)^2$, standard error $\text{SE}(\hat{\lambda}_t) = \sqrt{s_t^2 / S_{xx, t}}$, $t$-statistic $t_t = \hat{\lambda}_t / \text{SE}(\hat{\lambda}_t)$ (clamped to finite $[-1000, +1000]$ on exact noiseless fits for strict JSON safety), and $R_t^2 = \operatorname{clip}(1 - \text{SSE}_t / S_{yy, t}, 0, 1)$.
- **EWMA mode (`ewma_halflife > 0`):** Causal exponentially weighted least squares with weights $w_\tau = 2^{-(t - \tau) / h}$ and Kish effective degrees of freedom $n_{\text{eff}} = (\sum w_\tau)^2 / \sum w_\tau^2$.
- **Illiquidity Regime Classification (`LIQUID`, `THIN`, `TOXIC_IMPACT`):**
  - If explicit `(thin_lambda_threshold, toxic_lambda_threshold)` are supplied:
    - $\hat{\lambda}_t \ge \theta_{\text{toxic}} \land t_t \ge t_{\text{thin}} \implies$ `"TOXIC_IMPACT"`
    - $\hat{\lambda}_t \ge \theta_{\text{thin}} \land t_t \ge t_{\text{thin}} \implies$ `"THIN"`
    - Otherwise $\implies$ `"LIQUID"`.
  - If thresholds are omitted (self-calibrating causal regime detector): maintain the strictly causal baseline $\lambda_{\text{base}, t}$ as the 35th percentile of valid positive $\hat{\lambda}_\tau$ strictly prior to $t$ ($\tau < t$), defining $\text{ratio}_t = \hat{\lambda}_t / \lambda_{\text{base}, t}$:
    - $\text{ratio}_t \ge 4.0 \land t_t \ge 3.5 \implies$ `"TOXIC_IMPACT"`
    - $\text{ratio}_t \ge 2.0 \land t_t \ge 2.0 \implies$ `"THIN"`
    - Otherwise $\implies$ `"LIQUID"`.

---

### 3.3 Multi-Level Cont-Kukanov-Stoikov Order-Flow Imbalance (`compute_multilevel_ofi_causal`)

Across depth levels $m \in \{1, \dots, L\}$ (default $L = 5$, exponential decay $\rho = 0.6$):
$$w_m = \frac{\rho^{m-1}}{\sum_{j=1}^{L} \rho^{j-1}}, \qquad \sum_{m=1}^{L} w_m = 1.$$

Between consecutive valid books $t-1$ and $t$ (resetting across stale gaps):
$$e_t^{b,m} = \begin{cases}
+q_t^{b,m} & P_t^{b,m} > P_{t-1}^{b,m} \text{ or level new} \\
q_t^{b,m} - q_{t-1}^{b,m} & P_t^{b,m} = P_{t-1}^{b,m} \\
-q_{t-1}^{b,m} & P_t^{b,m} < P_{t-1}^{b,m} \text{ or level vanished},
\end{cases}
\qquad
e_t^{a,m} = \begin{cases}
-q_{t-1}^{a,m} & P_t^{a,m} > P_{t-1}^{a,m} \text{ or level vanished} \\
q_t^{a,m} - q_{t-1}^{a,m} & P_t^{a,m} = P_{t-1}^{a,m} \\
+q_t^{a,m} & P_t^{a,m} < P_{t-1}^{a,m} \text{ or level new}.
\end{cases}$$

Level-$m$ OFI and depth-weighted composite OFI:
$$\text{OFI}_t^{(m)} = e_t^{b,m} - e_t^{a,m}, \qquad \text{OFI}_t^{\text{w}} = \sum_{m=1}^{L} w_m \, \text{OFI}_t^{(m)}.$$

Sign invariants across all levels $m = 1, \dots, L$:
- Bid additions / price improvements $\implies \text{OFI}_t^{(m)} > 0$.
- Ask cancellations / lifts $\implies \text{OFI}_t^{(m)} > 0$.
- Ask additions / lower offers $\implies \text{OFI}_t^{(m)} < 0$.
- Bid cancellations / sweeps $\implies \text{OFI}_t^{(m)} < 0$.

Bounded instantaneous and causal rolling composite ML-OFI scores in $[-1, +1]$:
$$\widetilde{\text{OFI}}_t^{\text{inst}} = \frac{\text{OFI}_t^{\text{w}}}{\sum_{m=1}^L w_m (q_{t-1}^{b,m} + q_t^{b,m} + q_{t-1}^{a,m} + q_t^{a,m})} \in [-1, +1],$$
$$s_{\text{ml-ofi}, t} = \tanh\!\left(\frac{\sum_{\tau \in \mathcal{W}_t} \text{OFI}_\tau^{\text{w}}}{\max(2 \bar{S}_{\mathcal{W}_t}, \varepsilon)}\right) \in (-1, +1),$$
where $\bar{S}_{\mathcal{W}_t}$ is the causal rolling mean two-sided depth $\frac{1}{2}\sum_m w_m (q_\tau^{b,m} + q_\tau^{a,m})$ over $\mathcal{W}_t$.

---

### 3.4 FIFO Queue-Position Fill Probability & Optimal Passive Maker Quote Offset (`optimize_maker_quote_offset`)

For each side $s \in \{+1\text{ (bid)}, -1\text{ (ask)}\}$ and each candidate passive tick offset $k \in \{0, 1, \dots, K_{\max}\}$ (default $K_{\max} = 5$):

1. **Gross Spread Capture (bps relative to mid):**
   $$c_s(k) = s \cdot \frac{P_{\text{mid}} - P_{\text{quote}, s}(k)}{P_{\text{mid}}} \cdot 10^4 \approx h_{\text{bp}} + k \cdot \delta_{\text{bp}}.$$
2. **Cumulative FIFO Queue Ahead:**
   - At $k = 0$: $Q_{\text{ahead}, s}(0) = q_{\text{ahead}, s} + \frac{1}{2} q_{\text{ord}}$.
   - At $k \ge 1$: all L2 depth on side $s$ strictly closer to mid than $P_{\text{quote}, s}(k)$, plus FIFO queue ahead at level $k$, plus $\frac{1}{2} q_{\text{ord}}$.
3. **FIFO Fill Probability:**
   $$P_{\text{fill}, s}(k) = \operatorname{clip}\!\left(\exp\!\left(-\kappa_{\text{tick}} k - \frac{Q_{\text{ahead}, s}(k)}{V_{\text{arr}}}\right) \cdot \psi_{\text{flow}}(s, \Delta_{\text{micro}}),\; 0,\; 1\right),$$
   strictly decreasing in tick offset $k$ and queue depth $Q_{\text{ahead}, s}(k)$, where $\psi_{\text{flow}}(s, \Delta_{\text{micro}}) = \operatorname{clip}(\exp(-0.15 \, s \, z_{\text{micro}}), 0.5, 1.5)$ tilts arrival probability toward the side facing short-horizon order flow.
4. **Expected Adverse Selection Conditional on Fill (bps):**
   - Permanent Kyle impact of an informed sweep clearing our queue (and, when causal arrival volume $V_{\text{arr}}$ is supplied, bounded below by $\phi_{\text{arr}} V_{\text{arr}}$ so thinning touch depth never understates sweep impact):
     $$V_{\text{sweep}, s} = \max\!\left(q_{\text{ord}} + \phi_q q_{\text{ahead}, s},\; \phi_{\text{arr}} V_{\text{arr}}\right), \qquad \Lambda_{\text{bp}} = \frac{\max(\lambda_t, 0) \cdot V_{\text{sweep}, s}}{P_{\text{mid}}} \cdot 10^4.$$
   - Adverse directional microprice pressure against side $s$:
     $$A_{\text{micro}, s} = \max(-s \cdot \Delta_{\text{micro,bp}},\, 0), \qquad F_{\text{micro}, s} = \beta_{\text{fav}} \cdot \max(s \cdot \Delta_{\text{micro,bp}},\, 0).$$
   - Offset-dependent adverse selection (touch latency-sniping decays as $e^{-\eta_{\text{as}} k}$, while a fraction $\theta_{\text{tail}} \in (0, 1)$ of permanent Kyle impact persists even on deep sweeps):
     $$\mathbb{E}[\text{AS} \mid \text{fill}, s, k] = \left(\text{AS}_0 + (1 - \theta_{\text{tail}})\Lambda_{\text{bp}} + A_{\text{micro}, s}\right) e^{-\eta_{\text{as}} k} + \theta_{\text{tail}} \Lambda_{\text{bp}}.$$
5. **Expected Maker PnL Objective (bps, fees charged strictly upon fill):**
   $$\text{edge\_per\_fill}_s(k) = c_s(k) + F_{\text{micro}, s} - \mathbb{E}[\text{AS} \mid \text{fill}, s, k] - f_{\text{maker}},$$
   $$\mathbb{E}[\text{PnL}_s(k)] = P_{\text{fill}, s}(k) \cdot \text{edge\_per\_fill}_s(k).$$
6. **Optimal Selection & `PULL_QUOTE` Safety Gate:**
   - Choose $k_s^* = \arg\max_{k \in \{0,\dots,K_{\max}\}} \mathbb{E}[\text{PnL}_s(k)]$ among candidates with $\text{edge\_per\_fill}_s(k) > \text{min\_edge\_bp}$ and $P_{\text{fill}, s}(k) > 0$.
   - If **no** offset $k \in \{0, \dots, K_{\max}\}$ achieves positive net expected PnL (for example when expected adverse selection + maker fee exceeds achievable spread capture), set `side_action = "PULL_QUOTE"` (`offset = None`, `price = None`).
   - If inventory hits `±max_inventory_base`, the risk-increasing side is pulled while the risk-reducing side remains allowed (`GROUND_TRUTH.md` §0.1).

---

### 3.5 Causal L2 Queue-Priority Maker Replay (`simulate_microprice_maker_causal`)

- **Strict one-step causal sequencing:** Quotes posted after observing tick $t-1$ are evaluated for fills against tick $t$'s deduplicated aggressive trade volume before tick $t$ updates any estimator.
- **No mid fills:** Every fill executes at the resting passive ALO limit price (strictly `< best_ask` for bids, `> best_bid` for asks), paying `maker_fee_bp` on filled notional.
- **FIFO queue persistence:** Re-posting at the unchanged price preserves remaining queue priority (bounded above by current depth at that level); repricing to a new tick resets to back-of-queue (`queue_ahead_frac * level_depth`).
- **Realized markouts & adverse selection decomposition:** Evaluated post-hoc over horizons $H \in \{1000\text{ ms}, 5000\text{ ms}\}$ only for fills where the tape extends to $t_f + H$:
  $$\text{markout}_H(f) = s_f \frac{M_{f,H} - P_f}{P_f} \cdot 10^4, \qquad \text{AS}_H(f) = -s_f \frac{M_{f,H} - M_f}{M_f} \cdot 10^4.$$
- **Built-in honest baseline:** Runs an identical FIFO queue-priority `naive_touch_maker` ($k = 0$ on both sides, same fees, inventory cap, and `$10` minimum notional) side-by-side to isolate the exact net PnL, markout, and adverse-selection gains of microprice + Kyle's $\lambda$ + ML-OFI offset control.

---

## 4. Research Registration, Benchmarks & Failure Modes (`GROUND_TRUTH.md` §5 & §6)

1. **AR(1)-of-mid benchmark (`apex/micro/features.py:10-12`):** Before promoting any OFI/microprice rule on recorded Hyperliquid L2 tape, out-of-sample $R^2$ must beat an AR(1) mid-return baseline conditioned on the liquidity regime (`LIQUID`, `THIN`, `TOXIC_IMPACT`).
2. **Statistical gates (`GROUND_TRUTH.md` §5):** Deflated Sharpe Ratio (`DSR > 0.90` against firm trial count in `apex/trials.py`), PBO via CSCV, purged walk-forward with embargo, shuffled-label null control, 1-tick latency stress, and double-cost stress. Passing earns shadow/paper validation only — never automatic capital deployment.
3. **Failure modes handled fail-safe:** Stale quotes (`> 30 s`), crossed/locked books, zero touch depth, non-finite inputs, zero volume variance in Kyle's $\lambda$, duplicate WebSocket `tid` replays, and sub-`$10` dust orders all degrade safely without NaN/Inf or phantom fills.
