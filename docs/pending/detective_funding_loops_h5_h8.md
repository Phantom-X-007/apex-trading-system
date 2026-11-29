# Pre-Registration & Math Spec: Detective File Funding & Settlement Loops (H5–H8)

**Status:** DRAFT pre-registration specification (Wave 22-A, Track E #2). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until the code owner merges this registration and raises the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source strategy:** `docs/APEX_MASTER_STRATEGY.md` Section 14B (Detective File: H5 Settlement-Hour Drift, H6 Schedule-Mismatch Carry, H7 Funding-Cap Dislocation Convergence, H8 New Listing / Hyperp First-Hours Extreme Carry).
- **Implementation target:** [`apex/detective_funding_loops.py`](../../apex/detective_funding_loops.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.detective_funding_loops.v1"`).
- **Verification suite:** [`tests/test_detective_funding_and_flow.py`](../../tests/test_detective_funding_and_flow.py).
- **DSR discipline (`GROUND_TRUTH.md` §5):** Imports `REGISTRY_TRIALS` directly from `apex.trials` (never hardcoded) with cross-trial Sharpe standard deviation `FIRM_SR_SD = 0.91`.

---

## 0. Timestamp, Precision, Cost, and Causality Invariants

1. **Clock domains & closed bars (`GROUND_TRUTH.md` §0.2 & §2):**
   - All timestamps are UTC epoch milliseconds (`int`) or naive UTC bar opens.
   - An hourly OHLCV bar labelled $t$ covers $[t, t + 1\text{h})$ and closes at $t + 1\text{h}$; it is usable only at or after $t + 1\text{h}$.
   - A Hyperliquid hourly funding settlement stamped $T$ covers the hour ending at $T$ and is charged to positions held across $(entry, exit]$ (never paid at the entry instant).
   - Binance/Bybit/OKX discrete funding settles at $00{:}00, 08{:}00, 16{:}00$ UTC (8h symbols), $00, 04, 08, 12, 16, 20$ UTC (4h symbols), or hourly (1h symbols after cap/floor shortening).
   - Gaps in hourly bar series are NEVER bridged: returns require exact contiguous $\Delta t = 3{,}600{,}000\text{ ms}$.
2. **Funding sign convention (`GROUND_TRUTH.md` §1.1–§1.2):**
   - Positive funding rate $r > 0$: **longs pay shorts** (`rate * notional`).
   - Negative funding rate $r < 0$: **shorts pay longs**.
   - Cross-venue rate comparison ALWAYS annualizes on each venue's own clock:
     $$\text{APR}_v = r_v \cdot \frac{24}{\Delta_v} \cdot 365$$
     where $\Delta_v \in \{1, 4, 8\}$ is the active settlement interval in hours (must divide 24). Raw rates across mismatched clocks are never compared directly.
3. **Exact `decimal.Decimal` arithmetic & fail-closed validation:**
   - All rates, prices, basis points, notionals, borrow costs, and PnLs use exact `decimal.Decimal` (`prec=50` working context).
   - Inputs reject `float`, `bool`, `None`, `NaN`, `Inf`, non-positive prices, invalid intervals, future timestamps (`timestamp_ms > now_ms`), and stale telemetry (`now_ms - timestamp_ms > max_age_ms`) fail-closed (`ValueError`).
4. **Execution cost schedules (`GROUND_TRUTH.md` §1.1–§1.2, `apex/venue_profiles.py`):**
   - Hyperliquid perp: **maker `1.5 bp`/side** (`3.0 bp` RT), **taker `4.5 bp`/side** (`9.0 bp` RT).
   - Binance USD-M perp: **maker `2.0 bp`/side**, **taker `5.0 bp`/side** (base tier, unverified).
   - Bybit perp: **maker `2.0 bp`/side**, **taker `5.5 bp`/side** (base tier, unverified).
   - OKX perp: **maker `2.0 bp`/side**, **taker `5.0 bp`/side** (base tier, unverified).
   - Every trade evaluation reports **gross**, **maker net**, and **taker net** (plus explicit slippage where modeled).
5. **Causality & determinism proofs:**
   - Every time-series signal computes canonical `prefix_sha256` over decisions at $t \le t_{\text{cut}}$: mutating or appending bars strictly after $t_{\text{cut}}$ MUST leave `prefix_sha256` bit-for-bit identical (`hmac.compare_digest`).
   - Every decision and report carries a deterministic `snapshot_sha256` (no wall-clock timestamps or unseeded randomness).

---

## 1. H5 — Settlement-Hour Drift

### Mechanism & Counterparty
Fixed-clock CEX perp venues (Binance, Bybit, OKX) settle discrete funding at $S \in \{00, 08, 16\}$ UTC (8h) or $\{00, 04, 08, 12, 16, 20\}$ UTC (4h), whereas Hyperliquid averages the premium continuously and settles every 1h. Funding payers trim or hedge positions immediately before $S$ to dodge the discrete cash flow and re-enter after $S$, creating directional drift across both the CEX and HL books.

### Exact Causal Rule
Let $S$ be a discrete settlement timestamp on the coin's CEX clock (inferred strictly from causal prior settlement spacing $\Delta \in \{4, 8\}$ hours, defaulting to 8h).
- **Signal:** Most recent causal funding rate $F_{\text{sig}}$ settled at or before decision time $t$ (when both Binance and HL rates exist, use the causal Binance funding rate or continuous HL funding divergence $\Delta F = F_{\text{CEX}}/ \Delta - F_{\text{HL}}$; require $|F_{\text{sig}}| \ge F_{\min}$, default `1.5 bp` per CEX settlement / `0.25 bp/h` HL equivalent).
- **Pre-settlement leg** (held over $[S - 1\text{h}, S)$, decided at $S - 1\text{h}$ using only funding settled $\le S - 1\text{h}$):
  $$d_{\text{pre}} = -\operatorname{sign}(F_{\text{sig}})$$
  $$\text{Gross}_{\text{pre}} = d_{\text{pre}} \cdot \left(\frac{C_S}{C_{S-1\text{h}}} - 1\right) - d_{\text{pre}} \cdot F_{\text{HL}}(S)$$
- **Post-settlement leg** (held over $[S, S + 1\text{h})$, decided at $S$ using funding settled $\le S$):
  $$d_{\text{post}} = +\operatorname{sign}(F_{\text{sig}})$$
  $$\text{Gross}_{\text{post}} = d_{\text{post}} \cdot \left(\frac{C_{S+1\text{h}}}{C_S} - 1\right) - d_{\text{post}} \cdot F_{\text{HL}}(S + 1\text{h})$$
- **Net PnL (bp):**
  - $\text{Net}_{\text{maker}} = \text{Gross} - 2 \times 1.5\text{ bp} - 2 \times \text{slip}_{\text{bp}}$
  - $\text{Net}_{\text{taker}} = \text{Gross} - 2 \times 4.5\text{ bp} - 2 \times \text{slip}_{\text{bp}}$

### Controls, Stresses & Pass Bar
- **Random-hour control:** $N = 200$ deterministic seeded draws (`seed = 20261129`) selecting the exact same count of non-settlement UTC hours across the identical bar series with the identical causal funding sign and cost model.
- **Stresses:** 1-bar-late delay (`+1h`) and `2x` trading costs.
- **Pass bar:** Development Sharpe $\ge 0.75$ net (maker or taker, explicitly declared), mean net $> 0$ at `2x` cost and 1-bar late, beats random-hour control by $\ge +2\sigma$, $\ge 100$ trades, DSR $> 0.90$ (using `REGISTRY_TRIALS`). A gross-only positive drift that turns negative after maker (`3.0 bp` RT) or taker (`9.0 bp` RT) fees is classified honestly as `REAL_BUT_UNTRADEABLE` or `NO_EDGE`.

---

## 2. H6 — Schedule-Mismatch Carry

### Mechanism & Counterparty
Hold delta-neutral Leg A (discrete CEX: Binance/Bybit/OKX) across its discrete settlement $S_A$ while holding offsetting Leg B (Hyperliquid 1h or an offset CEX) off-schedule over $[S_A - x, S_A + y]$. Leg A collects the full discrete settlement $F_A(S_A)$ while Leg B incurs only the exact count $n_B$ of settlements falling strictly inside $(S_A - x, S_A + y]$.

### Dynamic Interval Shortening
When extreme funding binds a CEX venue's cap/floor, Binance/Bybit shorten the symbol's interval from `8h -> 4h -> 1h` (`GROUND_TRUTH.md` §1.2, `BINANCE_2025`). H6 explicitly tracks:
- `base_interval_h` vs `active_interval_h` (flagging `interval_shortened = active_interval_h < base_interval_h`).
- Exact annualized carry spread: $\text{APR}_A - \text{APR}_B$ (never raw rates).
- Exact net capture per unit notional over $(t_{\text{entry}}, t_{\text{exit}}]$:
  $$\text{GrossCarry}_{\text{bp}} = d \cdot \left(F_A - n_B \cdot F_B\right) \cdot 10{,}000, \quad d = \operatorname{sign}(F_A - n_B \cdot F_B)$$
  $$\text{Net}_{\text{maker}} = \text{GrossCarry}_{\text{bp}} - 2(\text{maker}_A + \text{maker}_B) - \text{slip}_{\text{rt}} - \text{basis\_haircut}_{\text{bp}}$$
  $$\text{Net}_{\text{taker}} = \text{GrossCarry}_{\text{bp}} - 2(\text{taker}_A + \text{taker}_B) - \text{slip}_{\text{rt}} - \text{basis\_haircut}_{\text{bp}}$$
- **Pass bar:** Positive net carry after all 4 execution legs, basis haircut, and slippage; exceeds `min_net_capture_bp` (`5.0 bp` default).

---

## 3. H7 — Funding-Cap Dislocation Convergence

### Mechanism & Counterparty
Hyperliquid caps native perp funding at $\pm 0.50\%/\text{h}$ (`50 bp/h`, measured binding on `MOVE` on 2026-11-26 in `GROUND_TRUTH.md` §1.1); CEX venues enforce symbol-specific caps (e.g. `0.30%`–`3.00%` per interval). When order-flow imbalance drives the perp-spot premium beyond the cap, funding can no longer fully penalize the crowded side, leaving the perp structurally dislocated from spot/oracle. Once cap pressure peaks and begins to release, the basis converges back toward parity.

### Exact Decision & Regime Logic
Let $C_v > 0$ be the venue's hourly funding cap (default `0.005` on HL), $r_t$ the current hourly funding rate, $r_{t-1}$ the prior hourly funding rate, and $p_t = (\text{mark}_t - \text{spot}_t)/\text{spot}_t$ the perp-vs-spot premium.
- **Cap utilization:** $u_t = |r_t| / C_v$.
- **Regime classification:**
  1. `CAP_BREACHED_PINNED`: $u_t \ge 0.90$ and $|p_t| > C_v$ and $|p_t| \ge |p_{t-1}|$ (pressure still building; **DO NOT fade yet** — avoid catching an accelerating squeeze!).
  2. `CAP_RELEASE_CONVERGENCE`: prior bar was pinned or extreme ($u_{t-1} \ge 0.90$ or `prior_cap_pinned == True`) AND pressure is releasing ($|r_t| < |r_{t-1}|$ or $|p_t| < |p_{t-1}|$) AND residual dislocation $|p_t| \ge p_{\min}$ (default `25 bp`). Trade direction $d = -\operatorname{sign}(p_t)$ (short perp / long spot on positive premium; long perp / short spot on negative discount).
  3. `NEAR_CAP_EXTREME`: $|r_t| \ge 0.0005$ (`5 bp/h` = `438%/yr` annualized) without reaching `0.90 * cap` — scored separately as an extreme-funding dislocation stress monitor (strictly distinguished from hard-cap events!).
  4. `NORMAL`: no actionable cap dislocation.
- **Expected convergence PnL (bp):**
  $$\text{GrossConv}_{\text{bp}} = \kappa \cdot |p_t| \cdot 10{,}000 + d \cdot \text{expected\_funding\_carry}_{\text{bp}}$$
  where $\kappa \in (0, 1]$ is the conservative convergence capture fraction (default `0.60`), less round-trip maker/taker fees and slippage.

### Real Local Data Plan (`data/funding` & `data/live_hl`)
Executed via `python -m apex.detective_funding_loops --run-local-data --data-root <path>`:
1. **Hard-cap audit (`|rate| >= 0.0045`):** Count every native HL hard-cap pinning episode across all 30 coins in `data/funding/hyperliquid_*.parquet` (2024–2026) and `data/live_hl/*_funding.parquet` (Apr–Nov 2026), reporting honest counts (including zero if none occurred in the 30-major `live_hl` window).
2. **Extreme-dislocation convergence test (`|rate| >= 0.0005` HL hourly / `>= 0.0020` Binance settlement):** On `data/live_hl` (where hourly `close` + `rate` both exist), measure causal forward convergence returns after peak-funding release vs random-hour control, gross, maker net (`1.5 bp`/side), and taker net (`4.5 bp`/side). On `data/funding` (2024–2026), measure funding-rate mean-reversion magnitude and hit rate following extreme peaks.

---

## 4. H8 — New Listing / Hyperp First-Hours Extreme Carry

### Mechanism & Counterparty
New Hyperliquid perps and pre-market ("hyperp") contracts frequently experience extreme directional demand during their first `72 hours`, generating annualized funding far above borrow costs.

### Hard Gates (Fail-Closed)
1. **Age gate:** $0 \le \text{hours\_since\_listing} \le 72$.
2. **Liquidity gate:** Both HL perp depth and hedge-venue depth $\ge \text{min\_depth\_usd}$ (default `$50,000`), and position notional $\le 10\%$ of the thinner book's visible depth.
3. **Borrow-cost & availability cap:** If shorting spot/hedge leg, `borrow_rate_apr <= max_borrow_rate_apr` (default `80%/yr`) and `borrow_available_usd >= position_notional_usd`.
4. **Hyperp pre-market guard:** Requires an executable hedge venue (`hedge_venue_available == True`), applies explicit pre-market risk haircut (`20 bp` default) and strict notional cap (`$10,000` default).
5. **Decayed net carry:** Over `eff_hold_h = min(expected_hold_hours, 72 - hours_since_listing)`:
   $$\text{NetCarry}_{\text{bp}} = \text{decay} \cdot |F_{\text{HL}}| \cdot \text{eff\_hold\_h} \cdot 10{,}000 - \text{hedge\_carry\_or\_borrow}_{\text{bp}} - \text{fees\_rt}_{\text{bp}} - \text{slip}_{\text{bp}} - \text{hyperp\_haircut}_{\text{bp}}$$
   Actionable only when all hard gates pass and $\text{NetCarry}_{\text{bp}} \ge 25\text{ bp}$.
