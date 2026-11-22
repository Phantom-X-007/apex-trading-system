# Microstructure Alpha & Adverse-Selection-Protected Passive Execution (`STRAT_MICROSTRUCTURE_ALPHA`)

**Status:** Pending draft specification (`docs/pending/STRAT_MICROSTRUCTURE_ALPHA.md`). Offline research & pure causal engine only (`order_path = "paper"` / simulation). Does **not** modify `docs/HL_EDGE.md`, `apex/trials.py`, `state/`, or `data/`.
**Governing rules:** `docs/GROUND_TRUTH.md` (§0.2, §1.1, §2, §5, §6), `docs/pending/audit_carry_maker24.md`, `docs/pending/strat_wave3_carry_maker_bounded.md`, and `docs/pending/INTAFACED_ADAPTER_SPEC.md` (§5).

---

## 1. Motivation & Lesson from APEX Alpha Wave 1 / Wave 3

Empirical execution research on recorded Hyperliquid BBO and trade tape in APEX Alpha Wave 1 (`carry_maker24`, `HL_EDGE 145`) uncovered a textbook microstructure asymmetry:

| Metric (`carry_maker24`, unbounded 24h passive ALO) | Observed Value | Microstructure Interpretation |
|---|---:|---|
| Median execution savings vs. immediate IOC taker | **+5.15 bp** | Maker/taker fee edge (`4.5 - 1.5 = +3.0 bp`) + half-spread capture + avoided `2.0 bp` taker impact |
| Mean execution savings vs. immediate IOC taker | **-0.19 bp** | Negative-skewness short-gamma trap: a small right-tail of informed sweeps chased 100–360 bp erased dozens of `+5 bp` passive wins |
| Buy-side mean savings | **-2.75 bp** | Unbounded re-pegging during directional rallies compounds implementation shortfall |

Wave 3 (`carry_maker_bounded`, `HL_EDGE 149`) showed that imposing a hard arrival-anchored drift cap (`abort_drift_bp`) cuts off unbounded runaway chasing. However, a pure price-drift barrier is **reactive**: it waits until price has already moved the full barrier distance before reacting, treats informed one-sided sweeps identically to noisy mean-reverting fluctuations, and ignores the 5x fee-differential gap between standard Hyperliquid perps and HIP-3 growth-mode markets.

This specification introduces a strictly causal, three-pillar microstructure alpha and passive execution engine:

1. **Multi-Level Cont-Kukanov-Stoikov Order-Flow Imbalance (`OFI_k`)** across L1/L3/L5 quote updates at multiple horizons (`5s`, `15s`, `30s`).
2. **Causal Volume-Synchronized Probability of Informed Trading (`CausalVPIN`)** computed incrementally on signed trade tape with exact volume-bucket carry-over and reconnect replay deduplication.
3. **Micro-Price Drift & Adverse-Selection-Protected Passive Execution (`SmartPassiveExecutor`)**, which posts post-only ALO quotes when VPIN and OFI are balanced/aligned, widens and skews passively under mild toxicity or pick-off flow, and **aborts chasing / crosses early (or defers)** when adverse mid drift exceeds the exact venue **fee-differential threshold** `(taker_fee_bp - maker_fee_bp) + half_spread_bp` under informed toxicity (with a hard arrival-anchored drift ceiling as backstop).

The engine is designed as pure causal Python (`stdlib + numpy` only, zero I/O, zero network/signing) to plug cleanly into **both**:
- **Intafaced House Market-Making** (`IntafacedHouseMM` toxicity gating, reservation-price skew, and asymmetric spread widening), and
- **Hyperliquid Perp & HIP-3 Growth-Mode Maker Execution** (rebalance and alpha execution under venue-exact fee and tick schedules).

---

## 2. Clock Domains, Freshness, Replay Hygiene & Venue Fee Schedules

### 2.1 Clock Separation (`docs/GROUND_TRUTH.md` §0.2, §6.1)

Every market event strictly separates two UTC millisecond clock domains and never mixes them:

| Clock Field | Domain | Role |
|---|---|---|
| `event_ms` | Exchange event timestamp (epoch UTC ms) | Measures quote/book staleness (`as_of_ms - event_ms`) and event duration |
| `recv_ms` | Local arrival / receipt timestamp (epoch UTC ms; defaults to `event_ms` in pure historical replay) | Governs causal availability: an event is **invisible** at decision time `as_of_ms` whenever `recv_ms > as_of_ms` |

**Causal Availability & Freshness Rules:**
- **Future exclusion:** Any snapshot or trade with `effective_recv_ms > as_of_ms` or `event_ms > as_of_ms` is strictly excluded.
- **Staleness exclusion:** Any BBO/book snapshot with `as_of_ms - event_ms > max_age_ms` (default `max_age_ms = 30_000 ms`, matching `MAX_BBO_AGE_MS = 30 s` in `GROUND_TRUTH.md` §6.1) or `effective_recv_ms - event_ms > max_age_ms` (stale upon arrival) is strictly excluded. If no fresh valid quote exists, the signal outputs `valid = False, is_stale = True, toxic_flag = True, alpha_score = 0.0` (fail-safe: never post blind passive liquidity into a stale book).
- **Book integrity:** Quotes with non-finite values, `bid <= 0`, `ask <= 0`, or crossed/locked markets (`bid >= ask`) are rejected.
- **WebSocket replay deduplication (`GROUND_TRUTH.md` §3):** ~3.7% of recorded Hyperliquid trade prints are reconnect replays carrying duplicate `tid`. Both `CausalVPIN` and `SmartPassiveExecutor` track seen non-`None` `tid`s and drop duplicates strictly causally so replays neither inflate VPIN nor double-fill resting orders.

### 2.2 Venue Fee & Tick Schedules (`docs/GROUND_TRUTH.md` §1.1)

| Venue Profile | Maker Fee $f_{\text{maker}}$ | Taker Fee $f_{\text{taker}}$ | Fee Diff $f_{\text{taker}} - f_{\text{maker}}$ | Default Taker Slip $\eta_{\text{slip}}$ | Fee-Diff Abort Threshold $\tau_{\text{fee}}$ (at $h = 1\text{ bp}$) |
|---|---:|---:|---:|---:|---:|
| **Hyperliquid Perp (base tier)** | `1.5 bp` | `4.5 bp` | `3.0 bp` | `2.0 bp` | **`4.0 bp`** |
| **HIP-3 Growth Mode (`xyz:` / `io:`)** | `0.3 bp` | `0.9 bp` | `0.6 bp` | `1.0 bp` | **`1.6 bp`** |
| **HIP-3 Standard Mode (`para:` / non-growth)** | `3.0 bp` | `9.0 bp` | `6.0 bp` | `1.0 bp` | **`7.0 bp`** |
| **Intafaced House MM (internal / HL hedge)** | `0.0 bp` | `4.5 bp` | `4.5 bp` | `2.0 bp` | **`5.5 bp`** |

**Economic Consequence of Fee-Schedule Sensitivity:**
On HIP-3 growth markets (`0.3 / 0.9 bp`), the maker/taker fee rebate shrinks by **5x** (`0.6 bp` vs `3.0 bp` on standard Hyperliquid perps). Waiting passively against informed adverse drift for a `0.6 bp` fee saving turns negative EV much faster; anchoring the early-abort barrier to $\tau_{\text{fee}}(t) = (f_{\text{taker}} - f_{\text{maker}}) + h_t$ automatically tightens adverse-selection protection on HIP-3 growth markets while preserving patience on standard perps.

**Hyperliquid 5-Significant-Figure Tick Rule (`docs/GROUND_TRUTH.md` §1.1):**
$$\text{tick}(p) = 10^{\lfloor \log_{10}(p) \rfloor - 4}.$$
Post-only ALO limit prices are quantized onto the tick grid and strictly clamped away from the opposing touch:
- Buy ($s = +1$): $p_{\text{lim}} = \min\!\left(\lfloor B / \text{tick} \rfloor \cdot \text{tick},\; A - \text{tick}\right) < A$.
- Sell ($s = -1$): $p_{\text{lim}} = \max\!\left(\lceil A / \text{tick} \rceil \cdot \text{tick},\; B + \text{tick}\right) > B$.

---

## 3. Exact Mathematical Specification

### 3.1 Multi-Level Cont-Kukanov-Stoikov Order-Flow Imbalance (`compute_ofi`)

Given two consecutive valid order-book snapshots $B_{n-1}$ and $B_n$ across levels $m \in \{1, \dots, L\}$ (default $L = 5$, covering L1, L3, and L5 depth), let $(P_{n-1}^{b,m}, q_{n-1}^{b,m})$ and $(P_n^{b,m}, q_n^{b,m})$ denote the $m$-th best bid price and size, and $(P_{n-1}^{a,m}, q_{n-1}^{a,m})$ and $(P_n^{a,m}, q_n^{a,m})$ denote the $m$-th best ask price and size (bids ordered descending, asks ordered ascending).

Per-level bid order-flow increment $e_n^{b,m}$:
$$e_n^{b,m} = \begin{cases}
+q_n^{b,m} & \text{if } P_n^{b,m} > P_{n-1}^{b,m} \quad \text{(bid price improvement / new higher level)} \\
q_n^{b,m} - q_{n-1}^{b,m} & \text{if } P_n^{b,m} = P_{n-1}^{b,m} \quad \text{(addition } > 0 \text{ or cancel/hit } < 0 \text{)} \\
-q_{n-1}^{b,m} & \text{if } P_n^{b,m} < P_{n-1}^{b,m} \quad \text{(bid level depleted / stepped down)}
\end{cases}$$

Per-level ask order-flow increment $e_n^{a,m}$:
$$e_n^{a,m} = \begin{cases}
-q_{n-1}^{a,m} & \text{if } P_n^{a,m} > P_{n-1}^{a,m} \quad \text{(ask level lifted / stepped up)} \\
q_n^{a,m} - q_{n-1}^{a,m} & \text{if } P_n^{a,m} = P_{n-1}^{a,m} \quad \text{(ask addition } > 0 \text{ or ask lift/cancel } < 0 \text{)} \\
+q_n^{a,m} & \text{if } P_n^{a,m} < P_{n-1}^{a,m} \quad \text{(new lower ask / aggressive offer)}
\end{cases}$$

Boundary convention for thin books when level $m \le L$ is present in only one snapshot:
- Present in $B_{n-1}$ only: $e_n^{b,m} = -q_{n-1}^{b,m}$ (or $e_n^{a,m} = -q_{n-1}^{a,m}$).
- Present in $B_n$ only: $e_n^{b,m} = +q_n^{b,m}$ (or $e_n^{a,m} = +q_n^{a,m}$).
- Absent in both: $e_n^{b,m} = e_n^{a,m} = 0$.

Exact level-$m$ Order-Flow Imbalance (in base units; $>0$ buying pressure, $<0$ selling pressure):
$$\text{OFI}_n^{(m)} = e_n^{b,m} - e_n^{a,m}.$$

Cumulative & depth-decayed multi-level summaries:
- $\text{OFI}_{L1} = \text{OFI}_n^{(1)}$, $\text{OFI}_{L3} = \sum_{m=1}^{\min(3, L)} \text{OFI}_n^{(m)}$, $\text{OFI}_{L5} = \sum_{m=1}^{\min(5, L)} \text{OFI}_n^{(m)}$.
- Depth-decayed weights $w_m = \rho^{m-1} / \sum_{j=1}^L \rho^{j-1}$ with default $\rho = 0.5$:
  $$\text{OFI}_n^{\text{w}} = \sum_{m=1}^L w_m \, \text{OFI}_n^{(m)}.$$
- Exact per-level volume bound $D_n^{(m)} = q_{n-1}^{b,m} + q_n^{b,m} + q_{n-1}^{a,m} + q_n^{a,m} \ge |\text{OFI}_n^{(m)}|$ (by triangle inequality on non-negative sizes), yielding a strictly bounded single-update normalized OFI:
  $$\widetilde{\text{OFI}}_n = \frac{\sum_{m=1}^L w_m \, \text{OFI}_n^{(m)}}{\sum_{m=1}^L w_m \, D_n^{(m)}} \in [-1, +1]$$
  (note: when only L1 is populated, $D_n^{(m)} = \text{OFI}_n^{(m)} = 0$ for $m \ge 2$, so $w_1$ cancels identically and $\widetilde{\text{OFI}}_n = \text{OFI}_n^{(1)} / D_n^{(1)}$).

**Multi-Horizon Normalized OFI:**
Over each causal horizon $H \in \{5\text{s}, 15\text{s}, 30\text{s}\}$ (clamped to $\le \text{max\_age\_ms}$), let $\mathcal{T}_H$ be all consecutive valid quote transitions ending within `(as_of_ms - H, as_of_ms]`. Let $\bar{S}_H = \frac{1}{|\mathcal{T}_H|} \sum_{i \in \mathcal{T}_H} \frac{1}{2} \sum_{m=1}^L w_m (q_i^{b,m} + q_i^{a,m})$ be the average weighted two-sided depth over horizon $H$. Then cumulative depth-multiples OFI is mapped smoothly into $(-1, +1)$:
$$s_{\text{ofi}}^{(H)} = \tanh\!\left(\frac{\sum_{i \in \mathcal{T}_H} \text{OFI}_i^{\text{w}}}{\max(2 \bar{S}_H, \varepsilon)}\right) \in (-1, +1).$$
Multi-horizon composite (default horizon weights $\alpha = (0.50, 0.30, 0.20)$ over active horizons):
$$s_{\text{ofi}} = \frac{\sum_{H} \alpha_H \, s_{\text{ofi}}^{(H)}}{\sum_{H} \alpha_H} \in (-1, +1).$$

---

### 3.2 Strictly Causal Volume-Bucket VPIN (`CausalVPIN`)

Following Easley, López de Prado, and O'Hara (2012), adapted to exact signed aggressor tape (`side in {+1, -1}`):

- Fix volume bucket size $V > 0$ (`bucket_vol`) and rolling window $N \ge 1$ (`n_buckets`, default `50`).
- Each incoming non-duplicate trade $(q_j, s_j)$ splits causally across bucket boundaries:
  - While remaining trade size $r > 0$: allocate $\Delta v = \min(r,\; V - v_{\text{cur}})$ to the active bucket's buy volume $v_{\text{cur}}^B$ (if $s_j > 0$), sell volume $v_{\text{cur}}^S$ (if $s_j < 0$), or $50/50$ if unsigned without tick-rule history.
  - Whenever $v_{\text{cur}}^B + v_{\text{cur}}^S = V$, append $(v_{\text{cur}}^B, v_{\text{cur}}^S)$ to a fixed-length rolling FIFO deque of capacity $N$, and reset the active bucket to $(0, 0)$.
- Let $k \in \{0, \dots, N\}$ be the number of completed buckets currently in the deque.
  - **Exact completed-bucket VPIN** (recomputed directly from the deque for zero floating-point accumulation drift):
    $$\text{VPIN} = \begin{cases}
    0 & \text{if } k < k_{\min} \\
    \dfrac{\sum_{i=1}^{k} |V_i^B - V_i^S|}{k \cdot V} \in [0, 1] & \text{if } k \ge k_{\min}.
    \end{cases}$$
  - **Continuous partial-bucket VPIN (`vpin_instant`)** for low-latency intraday reaction without tiny-trade spikes:
    - If $k = 0$: $|v_{\text{cur}}^B - v_{\text{cur}}^S| / V \in [0, 1]$ (shrunk smoothly by $v_{\text{cur}} / V$).
    - If $1 \le k < N$: $\dfrac{\sum_{i=1}^k |V_i^B - V_i^S| + |v_{\text{cur}}^B - v_{\text{cur}}^S|}{k \cdot V + v_{\text{cur}}} \in [0, 1]$.
    - If $k = N$: $\dfrac{\sum_{i=1}^N |V_i^B - V_i^S| - (v_{\text{cur}}/V)|V_1^B - V_1^S| + |v_{\text{cur}}^B - v_{\text{cur}}^S|}{N \cdot V} \in [0, 1]$.
  - **Signed bucket imbalance** (directional flow polarity in $[-1, +1]$):
    $$I_{\text{vpin}} = \frac{\sum_{i=1}^{k} (V_i^B - V_i^S)}{k \cdot V} \in [-1, +1] \quad (\text{or } (v_{\text{cur}}^B - v_{\text{cur}}^S) / V \text{ if } k = 0).$$

**Boundary Behaviour:**
- Pure one-sided informed sweep ($V_i^B = V, V_i^S = 0$): $\text{VPIN} \to 1.0$, $I_{\text{vpin}} \to +1.0$.
- Balanced two-sided market-making flow ($V_i^B = V_i^S = V/2$): $\text{VPIN} \to 0.0$, $I_{\text{vpin}} \to 0.0$.

---

### 3.3 Micro-Price Skew & Bounded Alpha Composite (`microprice_alpha_signal`)

For the latest fresh valid snapshot at `as_of_ms` with best bid/ask $(B, q^b)$, $(A, q^a)$, mid $m = \frac{1}{2}(B + A)$, and spread $s = A - B > 0$:

- **Volume-weighted micro-price:**
  $$P_{\text{micro}} = \frac{A \, q^b + B \, q^a}{q^b + q^a}, \qquad \Delta_{\text{micro,bp}} = \frac{P_{\text{micro}} - m}{m} \cdot 10^4.$$
- **Normalized multi-level book skew** (reduces identically to $(q^b - q^a)/(q^b + q^a)$ on L1-only BBO):
  $$s_{\text{micro}} = \frac{\sum_{m=1}^L w_m (q^{b,m} - q^{a,m})}{\sum_{m=1}^L w_m (q^{b,m} + q^{a,m})} \in [-1, +1].$$
- **Bounded directional alpha score** combining normalized multi-horizon OFI ($s_{\text{ofi}}$), micro-price skew ($s_{\text{micro}}$), and VPIN-weighted signed trade flow ($s_{\text{flow}} = \text{VPIN}_{\text{eff}} \cdot I_{\text{vpin}}$) with normalized weights $(w_{\text{ofi}}, w_{\text{micro}}, w_{\text{flow}}) = (0.50, 0.30, 0.20)$:
  $$\alpha_{\text{raw}} = w_{\text{ofi}} s_{\text{ofi}} + w_{\text{micro}} s_{\text{micro}} + w_{\text{flow}} s_{\text{flow}},$$
  $$\alpha = \operatorname{clip}\!\left(\alpha_{\text{raw}} \cdot (1 + 0.25 \cdot \text{VPIN}_{\text{eff}}),\; -1.0,\; +1.0\right) \in [-1, +1].$$
- **Toxicity classification:**
  - `is_stale == True` or `valid == False` $\implies$ `toxicity_regime = "stale"`, `toxic_flag = True`, `alpha_score = 0.0`.
  - $\text{VPIN}_{\text{eff}} \ge \theta_{\text{toxic}}$ (default `0.70`) $\implies$ `toxicity_regime = "toxic"`, `toxic_flag = True`.
  - $0.6 \theta_{\text{toxic}} \le \text{VPIN}_{\text{eff}} < \theta_{\text{toxic}}$ $\implies$ `toxicity_regime = "elevated"`, `toxic_flag = False`.
  - Otherwise $\implies$ `toxicity_regime = "low"`, `toxic_flag = False`.

---

### 3.4 Adverse-Selection-Protected Passive Execution (`SmartPassiveExecutor`)

For a parent order `(target_side s in {+1, -1}, target_qty Q > 0)` arriving at first fresh valid event $e_0$ with arrival mid $m_0$ and half-spread $h_0 = \frac{A_0 - B_0}{2 m_0} \cdot 10^4\text{ bp}$:

1. **Realistic FIFO Queue-Position Fill Model (never instant top-of-book fill):**
   - Upon posting (or re-pegging) at ALO price $p_{\text{lim}}$, initialize `queue_ahead = queue_ahead_frac * touch_sz` (default `0.50`).
   - Only strictly subsequent trade prints (`idx > last_post_idx`, deduplicated by `tid`) can fill the resting order:
     - **Trade strictly through $p_{\text{lim}}$** (`trade_px < p_lim` for buy; `trade_px > p_lim` for sell): clears queue, fills $\min(Q_{\text{rem}}, q_{\text{trade}})$ at $p_{\text{lim}}$ paying `maker_fee_bp`.
     - **Trade at $p_{\text{lim}}$ on opposing aggressive side** (`trade_side <= 0` for buy; `trade_side >= 0` for sell): drains `queue_ahead` first, then fills $\min(Q_{\text{rem}}, \max(0, q_{\text{trade}} - \text{drained}))$ at $p_{\text{lim}}$ paying `maker_fee_bp`.

2. **Causal Toxicity & Fee-Differential State Machine (on each fresh valid event $e_k$):**
   Let:
   - Arrival-anchored adverse mid drift: $\Delta_{\text{arr}}(k) = s \cdot (m_k / m_0 - 1) \cdot 10^4\text{ bp}$.
   - Quote-anchored drift: $\Delta_{\text{lim}}(k) = s \cdot (m_k / p_{\text{lim}} - 1) \cdot 10^4\text{ bp}$.
   - Exact venue fee-differential threshold:
     $$\tau_{\text{fee}}(k) = (f_{\text{taker}} - f_{\text{maker}}) + h_k \text{ bp}.$$
   - Directional alignment relative to our side: $\psi_{\text{runaway}}(k) = s \cdot \alpha_k$ (`> 0` flow running away from us; `< 0` flow crashing into our resting quote / pick-off risk).

   State transitions (strictly in priority order):
   - **Rule 0 (Stale quote guard):** If `effective_recv_ms - event_ms > max_age_ms` or invalid BBO, hold / skip (`stale_events_skipped += 1`); never post or re-peg on stale quotes.
   - **Rule 1 (Hard arrival-anchored adverse-drift abort):** If $\Delta_{\text{arr}}(k) \ge \Delta_{\max}$ (`max_adverse_drift_bp`, default `12.0 bp`), cancel resting ALO immediately. Under `abort_action == "cross_early"` (default), sweep $Q_{\text{rem}}$ as IOC taker at opposing touch + $\eta_{\text{slip}}$ + $f_{\text{taker}}$; under `"defer"`, pull resting quote and defer.
   - **Rule 2 (Fee-differential toxicity early abort):** Once VPIN has warmed up (`completed_buckets >= vpin_min_buckets`, default `2`, preventing single-trade noise triggers), if $\text{VPIN}_{\text{eff}} \ge \theta_{\text{abort}}$ (`vpin_abort`, default `0.75`) AND $\Delta_{\text{arr}}(k) \ge \tau_{\text{fee}}(k)$ AND flow is not pushing toward our fill ($\psi_{\text{runaway}}(k) \ge -0.10$), immediately abort chasing and cross early (or defer). This is the core right-tail protection mechanism and automatically tightens on HIP-3 growth markets (`tau_fee ~ 1.6 bp`) vs. HL perps (`tau_fee ~ 4.0 bp`).
   - **Rule 3 (Pick-off defense — widen / skew on mild or adverse incoming toxicity):** If $\text{VPIN}_{\text{eff}} \ge \theta_{\text{widen}}$ (default `0.60 * vpin_abort = 0.45`) AND incoming informed flow threatens to run over our resting quote ($\psi_{\text{runaway}}(k) \le -0.25$), step the passive ALO quote *behind* the touch by:
     $$d_{\text{widen}}(k) = \max\!\left(\text{tick\_bp},\; \min\!\left(\tau_{\text{fee}}(k),\; 0.5 \cdot \tau_{\text{fee}}(k) \cdot \frac{\text{VPIN}_{\text{eff}}}{\theta_{\text{abort}}}\right)\right)$$
     quantized strictly onto the ALO tick grid (lower bid for buy, higher ask for sell), resetting queue position cleanly. Never crosses the spread when price is moving in our favor.
   - **Rule 4 (Bounded passive step-up):** Otherwise, if $\text{VPIN}_{\text{eff}} < \theta_{\text{abort}}$, $\Delta_{\text{lim}}(k) > \max(h_k + 2.0, \tau_{\text{fee}}(k))$, and `reprices < max_reprices` (default `2`), re-post ALO at the new touch and reset `queue_ahead = queue_ahead_frac * new_touch_sz`.
   - **Rule 5 (Horizon fallback):** At `event_ms >= t_0 + horizon_ms` (or end-of-tape when `abort_action == "cross_early"`), sweep any remaining unfilled quantity via IOC taker at the last fresh opposing touch + $\eta_{\text{slip}}$ + $f_{\text{taker}}$.

3. **Benchmark Comparison (`simulate_smart_passive_execution`):**
   Evaluates three engines deterministically on the **exact same tape**:
   - `immediate_taker`: IOC taker sweep at arrival opposing touch + $\eta_{\text{slip}}$ + $f_{\text{taker}}$.
   - `naive_chasing_maker`: Unbounded ALO chaser (`naive_reprice_bp = 5.0`, `naive_max_reprices = 24`, no VPIN/OFI awareness, no arrival-anchored abort cap) reproducing the Wave 1 `carry_maker24` short-gamma failure mode.
   - `adverse_protected_maker`: Full `SmartPassiveExecutor`.

   Implementation shortfall (positive = cost, negative = price improvement):
   $$\text{IS}_{\text{strat}} = s \cdot \left(\frac{\bar{p}_{\text{exec}}^{\text{eff}}}{m_0} - 1\right) \cdot 10^4 \text{ bp}, \qquad \text{savings\_vs\_taker} = \text{IS}_{\text{taker}} - \text{IS}_{\text{strat}}.$$

   Post-trade analytical markout (strictly post-trade; never fed back into decisions):
   $$\text{markout}_{T} = \frac{\sum_j q_j \cdot s \cdot \left(\frac{m(t_j + T)}{p_j} - 1\right) \cdot 10^4}{\sum_j q_j}.$$

---

## 4. Dual Integration Architecture

### 4.1 Intafaced House Market-Making Plug-In (`docs/pending/INTAFACED_ADAPTER_SPEC.md` §5.1)

`SmartPassiveExecutor.compute_mm_quote_guidance(signal, inventory, max_inventory, fee_schedule, ...)` maps any causal `MicrostructureSignal` into a pure, immutable `MMQuoteGuidance` object with zero runtime coupling to `IntafacedVenueAdapter`:

- **Toxicity pullback:** passes `toxic_score = signal.vpin` directly to `IntafacedHouseMM.compute_quotes(..., toxic_score=signal.vpin)`; halts both sides (`recommended_action = "pull_both_toxic"`) whenever `signal.toxic_flag` is set or quotes are stale (`"halt_stale"`).
- **Alpha reservation-price skew:** computes `reservation_skew_bp = k_alpha * signal.alpha_score * max(signal.spread_bp, 1.0)` (bounded) so the house MM shifts its reservation price *ahead* of informed OFI/micro-price drift instead of offering stale free options.
- **Asymmetric side widening:** under elevated VPIN (`[vpin_widen, vpin_abort)`), widens total spread by `spread_multiplier = 1.0 + c_tox * (vpin / vpin_abort)` and adds extra `bid_offset_bp` (when `alpha_score < 0`, sellers hitting bids) or `ask_offset_bp` (when `alpha_score > 0`, buyers lifting asks) to defend the vulnerable side.

### 4.2 Hyperliquid Perp & HIP-3 Growth-Mode Maker Execution Plug-In

- Instantiate `SmartPassiveExecutor` with `HL_PERP_FEES` (`1.5 / 4.5 bp`, `slip = 2.0 bp`) for native perps or `HIP3_GROWTH_FEES` (`0.3 / 0.9 bp`, `slip = 1.0 bp`) for builder growth markets (`xyz:`, `io:`).
- Operates strictly offline/shadow until registered in `docs/HL_EDGE.md`, validated on recorded tape, and explicitly authorized by the owner per `AGENTS.md` and `docs/GROUND_TRUTH.md` §5.

---

## 5. Research Discipline, Controls & Verification Gates (`docs/GROUND_TRUTH.md` §5–§6)

Before any promotion beyond offline simulation:
1. **Registration:** Merge this draft into `docs/HL_EDGE.md` (assigning a single cluster and raising `REGISTRY_TRIALS`) before opening any real-tape holdout.
2. **Offline Unit & Invariance Gates (verified in `tests/test_microstructure_alpha.py`):**
   - Exact Cont-Kukanov-Stoikov `OFI_k` sign and magnitude on bid additions, cancellations, price steps, and ask lifts across L1/L3/L5.
   - `CausalVPIN` convergence toward `1.0` under one-sided informed sweeps vs. remaining low (`< 0.15`) under balanced flow, plus multi-bucket trade splitting and `tid` replay deduplication.
   - `adverse_protected_maker` strictly cutting right-tail adverse-selection loss vs. `naive_chasing_maker` on synthetic toxic-drift tapes while capturing maker fee+spread savings on balanced/mean-reverting tapes.
   - Exact HIP-3 growth-mode (`0.3 / 0.9 bp`) vs. Hyperliquid perp (`1.5 / 4.5 bp`) fee-differential threshold sensitivity.
   - Stale-quote exclusion (`> 30,000 ms`) and event-time vs. receipt-time latency causality.
   - **Bit-for-bit lookahead perturbation invariance** across `CausalVPIN`, `microprice_alpha_signal` / `compute_microstructure_series`, and `SmartPassiveExecutor` / `simulate_smart_passive_execution`, plus shuffled-label null control.
   - **AST static safety verification:** pure `stdlib + numpy` only; zero network, file-I/O, wallet, key, or signing imports/tokens.
3. **Real-Tape Out-of-Sample Bar (for subsequent registered tape study):**
   - Day-clustered bootstrap 95% lower CI `> 0.0 bp` vs. immediate IOC taker across carry coins and both sides.
   - Strict improvement in both mean savings and worst-5% CVaR relative to unbounded `carry_maker24` on matched coin-day-side windows.
   - Deflated Sharpe (`DSR > 0.90`), PBO via CSCV, and purged walk-forward validation on any directional alpha use (`GROUND_TRUTH.md` §5, §6.3).
