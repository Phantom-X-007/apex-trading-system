# Alpha Wave 3 Math Spec — Section 149 / Cluster 318: `carry_maker_bounded`

**Status:** Pre-registered in `docs/HL_EDGE.md` Section 149 (Cluster 318; trial count raised to 320) BEFORE any execution on real Hyperliquid tape (`data/hl/tape/`).

## 1. Problem & Microstructure Hypothesis

Wave 1 (`HL_EDGE 145`, `carry_maker24`) demonstrated on real recorded Hyperliquid BBO + trade tape that resting passive ALO orders save **+5.149 bp on the median window** (combining the `4.5 - 1.5 = +3.0 bp` maker/taker fee advantage, spread capture, and avoided `2.0 bp` taker market impact). However, its **mean savings fell to `-0.189 bp`** (`t = -0.246`, buy mean `-2.745 bp`) because allowing up to 24 unbounded `15 bp` passive re-pegs over 24 hours created a classic negative-skewness short-gamma trap: a handful of directional sweeps chased 100–360 bp away from arrival mid erased dozens of `+5 bp` passive wins.

Under a driftless/weak-drift microstructure barrier model starting at arrival mid $m_0$ with effective queue-clearing distance $d_L \approx 2\text{ bp}$ and a hard adverse-drift abort barrier $D$ bp above $m_0$ (for a buy), the passive fill probability is $p_{\text{fill}} \approx D / (D + d_L)$ and worst-case loss relative to immediate taker is capped at $\approx -D$ bp. Allowing at most 2 small bounded passive step-ups (`reprice_bp = 5.0 bp`, `max_reprices = 2`) strictly inside a hard arrival-anchored abort cap (`abort_drift_bp = 15.0 bp`) bounds the left tail while preserving `> 60%` passive maker fill ratio.

## 2. Exact Mathematical Specification

### Clock, Units & Data Contract
- Source: real Hyperliquid recorded tape `data/hl/tape/{bbo,trades}/<YYYY-MM-DD>/<HH>.{parquet,csv.gz}` (read-only).
- Timestamps: exchange event time `ts_ms` (epoch UTC milliseconds), merged strictly in non-decreasing order.
- Replay hygiene: duplicate trade prints (`tid` duplicates from WebSocket reconnect replays, ~3.7% per `docs/GROUND_TRUTH.md` §3) are dropped before simulation so no replayed print can double-fill a resting order.
- BBO resolution: full recorded 1-second BBO cadence (no artificial 10-second thinning).
- Tick size (Hyperliquid 5-significant-figure rule, `docs/GROUND_TRUTH.md` §1.1):
  $$\text{tick}(p) = 10^{\lfloor \log_{10}(p) \rfloor - 4}.$$
- Post-only ALO price:
  - Buy (`side = +1`): $p_{\text{lim}} = \lfloor \text{bid} / \text{tick} \rfloor \cdot \text{tick}$, clamped strictly `< ask`.
  - Sell (`side = -1`): $p_{\text{lim}} = \lceil \text{ask} / \text{tick} \rceil \cdot \text{tick}$, clamped strictly `> bid`.

### Causal State Transitions (`BoundedMakerConfig`)
Parameters (locked pre-run):
- `horizon_s = 14400.0` (4 hours)
- `queue_frac = 0.50` (conservative 50% of top-of-book depth ahead of our resting order)
- `reprice_bp = 5.0` (step-up trigger relative to current `p_lim`)
- `max_reprices = 2` (maximum 2 bounded passive reprices)
- `abort_drift_bp = 15.0` (**hard abort cap anchored to arrival mid $m_0$**)
- `maker_fee_bp = 1.5`, `taker_fee_bp = 4.5`, `taker_slip_bp = 2.0` (`docs/GROUND_TRUTH.md` §1.1)
- `markout_s = 300.0` (5-minute post-fill adverse selection measurement)

At arrival event $e_0$ (`ts_ms = t_0`):
- Arrival mid $m_0 = \frac{1}{2}(\text{bid}_0 + \text{ask}_0)$.
- Immediate IOC taker benchmark:
  $$p_{\text{imm}} = \begin{cases} \text{ask}_0 (1 + 2\times 10^{-4}) & \text{side} = +1 \\ \text{bid}_0 (1 - 2\times 10^{-4}) & \text{side} = -1 \end{cases}, \qquad \text{IS}_{\text{taker}} = \text{side}\cdot\left(\frac{p_{\text{imm}}}{m_0} - 1\right)\cdot 10^4 + 4.5.$$
- Post initial ALO order at $p_{\text{lim},0}$ with `queue_ahead = 0.50 * touch_sz_0`.

For each strictly causal subsequent event $e_k$ (`ts_ms < t_0 + horizon_ms`, `remaining > 0`):
1. **Passive Fill Accounting:**
   - Trade strictly through $p_{\text{lim}}$ (`trade_px < p_lim` for buy; `trade_px > p_lim` for sell): clears queue, fills $\min(\text{remaining}, \text{trade\_sz})$ at $p_{\text{lim}}$ paying `1.5 bp` maker fee.
   - Trade at $p_{\text{lim}}$ on opposing aggressive side: drains `queue_ahead` first, then fills remainder at $p_{\text{lim}}$ paying `1.5 bp` maker fee.
2. **Hard Arrival-Anchored Adverse-Drift Abort:**
   - Compute $\Delta_{\text{arr}} = \text{side}\cdot(\text{mid}_k / m_0 - 1)\cdot 10^4$.
   - If $\Delta_{\text{arr}} \ge 15.0\text{ bp}$: cancel resting ALO immediately and sweep all `remaining` as IOC taker at current opposing touch + `2.0 bp` slippage + `4.5 bp` taker fee. Terminate order (`aborted = True`).
3. **Bounded Passive Reprice (only if not aborted):**
   - Compute $\Delta_{\text{lim}} = \text{side}\cdot(\text{mid}_k / p_{\text{lim}} - 1)\cdot 10^4$.
   - If $\Delta_{\text{lim}} > 5.0\text{ bp}$ and `reprices < 2`: cancel and re-post passively at new touch (`reprices += 1`), resetting `queue_ahead = 0.50 * new_touch_sz`.
4. **Timeout Fallback:**
   - At `ts_ms >= t_0 + 14400_000`, sweep any `remaining > 0` via IOC taker at last valid opposing touch + `2.0 bp` slip + `4.5 bp` fee.

### Metrics & Diagnostics
- Implementation shortfall: $\text{IS}_{\text{passive}} = \text{side}\cdot(\bar{p}_{\text{exec}} / m_0 - 1)\cdot 10^4$ (inclusive of fees & taker fallback).
- Execution savings: $\text{savings\_bp} = \text{IS}_{\text{taker}} - \text{IS}_{\text{passive}}$ (`> 0` beats immediate taker).
- Maker fill ratio: $q_{\text{maker}} / q_{\text{target}}$.
- 5-minute post-fill adverse selection markout (volume-weighted over maker fills):
  $$\text{markout}_{5\text{m}} = \text{side}\cdot\left(\frac{m(t_{\text{fill}} + 300\text{s})}{p_{\text{fill}}} - 1\right)\cdot 10^4.$$
- Paired t-stat across windows AND **day-clustered bootstrap 95% CI** (2,000 deterministic draws resampling whole tape days to respect cross-coin intraday correlation).
- Direct matched paired comparison against unbounded `carry_maker24` on the exact same coin-day-side windows (mean savings and worst-5% tail savings CVaR-5%).

## 3. Sample & Pre-Registered Pass Bar

- **Sample:** ALL available real HL tape days in `data/hl/tape/{bbo,trades}` with `>= 4` hours of BBO & trade files across the 10 carry coins (`BTC, ETH, SOL, HYPE, XRP, DOGE, AAVE, AVAX, SUI, LINK`) × 2 sides (`+1, -1`), `$10,000` parent order per window starting at each day's first available hour.
- **Pass Bar (ALL required):**
  1. `mean_savings_bp > 1.5` bp per side vs immediate IOC taker.
  2. Window paired `t_stat >= 2.0` AND day-clustered bootstrap 95% lower CI `> 0.0` bp.
  3. `mean_maker_ratio >= 0.60`.
  4. Positive mean savings on **both** buy (`> 0.0` bp) and sell (`> 0.0` bp) sides.
  5. Strictly improves both mean savings AND worst-5% tail shortfall (CVaR-5%) relative to unbounded `carry_maker24` on the exact same windows.
- **One cluster, one trial (Cluster 318).**
