# Pre-Registration: Real Two-Sided Market-Making (H3) & Speed Holes (H14, H15, H16)

- **Status:** Pre-registered before any real-data run (`docs/pending/mm_and_speed_holes_h3_h14_h16.md`; awaits code-owner merge into `docs/HL_EDGE.md` and `apex/trials.py`).
- **Current firm trial count:** `REGISTRY_TRIALS = 320` (`apex/trials.py`). Proposed increment upon merge: **+4 trials** (`h3_real_mm_unified`, `h14_post_swap_backrun`, `h15_cross_chain_congestion`, `h16_slow_prediction_public`).
- **Module:** `apex/real_mm_and_speed_holes.py` (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
- **Source specification:** `docs/APEX_MASTER_STRATEGY.md` Section 14B (`H3`, `H14`, `H15`, `H16`) and Section 15 (Track E #4–#5); `docs/GROUND_TRUTH.md` §0 & §6; `docs/HL_EDGE.md` §§101, 102, 104, 122 (`leadlag_mm` #273, `xyz_mm` #274, `dex_twins` #276, `maker_46_243` #293).
- **Hard Line 1 Compliance (Non-Negotiable):**
  - **H3:** Genuine two-sided post-only liquidity at our own risk. Zero wash trading, zero self-matching (`no_wash_self_match = True`), zero spoofing.
  - **H14:** Strictly post-swap backrun arbitrage (`is_backrun_only = True`). Zero frontrunning or sandwiching of user transactions.
  - **H16:** Strictly **public official data** (`source_visibility == "PUBLIC_OFFICIAL"` and `is_publicly_verifiable is True`). Fails closed on any non-public, leaked, insider, or unverified source.
- **Venue/Legal Note (flagged once per Operating Stance):** Kalshi requires a US entity; Polymarket has jurisdiction restrictions; Solana/EVM speed-stack execution requires dedicated Frankfurt/AMS/NY or Tokyo VPS infrastructure and owner-controlled hot wallets before micro-live.

---

## 1. H3 — Real Two-Sided Market-Making (`compute_h3_two_sided_quotes`)

### 1.1 Mechanism & Coverage
Unifies passive post-only two-sided quoting across `xyz_mm` (#274 — HIP-3 `xyz:` growth mode `0.3/0.9 bp` & standard `3.0/9.0 bp` stress), `leadlag_mm` (#273 — HL crypto perps with Binance 250 ms lead-lag cancel gate), `maker_46_243` (#293 — resting maker execution wrapper for `tradfi_fund` #46 / `lead_lag` #243), and new PumpSwap/Raydium/HL listings.

### 1.2 Exact Math Specification
All inputs and intermediates use exact 50-digit `decimal.Decimal` (`floats`, `bools`, `NaN`, `Inf` fail closed).

Given public top-of-book $0 < B < A$, mid $m = (B + A)/2$, tick size $\Delta_p > 0$, lot size $\Delta_q > 0$, fractional volatility $\sigma \ge 0$ ($\text{s}^{-1/2}$), horizon $\tau > 0$ (s), risk aversion $\gamma > 0$, arrival decay $\kappa > 0$, signed inventory units $I$, and hard notional cap $C_{\max} > 0$:

1. **Inventory ratio & Avellaneda-Stoikov reservation price:**
   $$q = \text{clip}\!\left(\frac{I \cdot m}{C_{\max}},\; -1,\; +1\right), \qquad \Delta r_{\text{rel}} = \text{clip}\!\left(q \gamma \sigma^2 \tau,\; -0.25,\; +0.25\right), \qquad r = m (1 - \Delta r_{\text{rel}})$$
   Long inventory ($q > 0$) lowers $r < m$ to deter bids and incentivize asks; short inventory ($q < 0$) raises $r > m$.

2. **Optimal half-spread & fee/market floors:**
   $$\delta_{\text{AS}} = \frac{1}{2}\gamma\sigma^2\tau + \frac{1}{\gamma}\ln\!\left(1 + \frac{\gamma}{\kappa}\right)$$
   $$\delta_{\text{base}} = \max\!\left(\delta_{\text{AS}},\; \frac{\delta_{\min,\text{bp}} + \max(0, f_{\text{maker,bp}})\cdot \mu_{\text{fee}}}{10{,}000},\; \frac{A - B}{2m}\right)$$

3. **Adverse-selection / toxic-flow widen & directional pull guard:**
   - **Full pull (`PULL_BOTH`):** `jump_vol_ratio >= jump_pull_ratio` (default `4.0`) OR `vpin_toxicity >= vpin_pull_threshold` (default `0.80`).
   - **Directional lead-lag pull (`#273`):** `lead_venue_move_bp >= +lead_pull_threshold_bp` (default `+2.0 bp`) pulls **ASK** (`PULL_ASK`); `lead_venue_move_bp <= -lead_pull_threshold_bp` pulls **BID** (`PULL_BID`).
   - **Multiplicative spread widening:** For intermediate toxicity above soft thresholds (`jump_widen_ratio = 2.0`, `vpin_widen_threshold = 0.55`, `lead_widen_threshold_bp = 1.0 bp`):
     $$W = 1 + \text{slope} \cdot \left(\text{excess}_{\text{jump}} + \text{excess}_{\text{vpin}} + \text{excess}_{\text{lead}}\right), \qquad \delta_{\text{eff}} = W \cdot \delta_{\text{base}}$$

4. **Post-only, outward tick quantization & self-cross (`no_wash_self_match = True`) invariants:**
   $$P_{\text{bid}} = \left\lfloor \min\!\left(r(1 - \delta_{\text{eff}}),\; A - \Delta_p,\; P_{\text{own\_ask}} - \Delta_p\right) \right\rfloor_{\Delta_p}$$
   $$P_{\text{ask}} = \left\lceil \max\!\left(r(1 + \delta_{\text{eff}}),\; B + \Delta_p,\; P_{\text{own\_bid}} + \Delta_p\right) \right\rceil_{\Delta_p}$$
   Strictly asserted: $0 < P_{\text{bid}} < P_{\text{ask}}$, $P_{\text{bid}} < A$, $P_{\text{ask}} > B$, $P_{\text{bid}} < P_{\text{own\_ask}}$, $P_{\text{ask}} > P_{\text{own\_bid}}$. Any fill with `counterparty_is_self = True` fails closed immediately.

5. **Hard inventory cap & soft linear taper:**
   - $I \cdot m \ge +C_{\max} \implies$ `bid_active = False`, `bid_size = 0` (ask remains active to reduce risk).
   - $I \cdot m \le -C_{\max} \implies$ `ask_active = False`, `ask_size = 0` (bid remains active to reduce risk).
   - Between `soft_inventory_frac` (default `0.60`) and `1.0`, the risk-increasing side tapers linearly to `0`. Sizes round down (`ROUND_FLOOR`) to `lot_size` and deactivate if notional `< min_notional_usd` (`$10` HL minimum).

6. **Exact maker fee/rebate & markout P&L attribution:**
   For each causal own fill (`fill_ts_ms <= markout_ts_ms <= decision_ts_ms`) with sign $s \in \{+1, -1\}$, qty $Q$, fill price $P$, ref mid $M$, markout mid $A$, and signed maker fee $f_{\text{maker,bp}}$ (negative = VIP rebate):
   $$\text{SpreadCapture} = s Q (M - P), \qquad \text{MarkoutPnL} = s Q (A - M), \qquad \text{FeeRebatePnL} = -(Q P)\frac{f_{\text{maker,bp}}}{10{,}000}$$
   $$\text{NetPnL} = \text{SpreadCapture} + \text{MarkoutPnL} + \text{FeeRebatePnL} = s Q (A - P) - (Q P)\frac{f_{\text{maker,bp}}}{10{,}000}$$

---

## 2. H14 — Post-Swap Backrun Arbitrage (`evaluate_h14_backrun_arb`)

### 2.1 Mechanism
After a large DEX swap pushes a pool price $P_{\text{pool}}$ away from the CEX reference mid $P_{\text{cex}}$, submit a clean atomic backrun bundle (`is_backrun_only = True`) immediately *after* the swap to restore the pool to the no-arb boundary, capturing zero-capital net profit after swap fee, CEX hedge fee, flash-loan fee, base gas, and competitive Jito/PGA validator tip.

### 2.2 Exact Closed-Form Sizing (CPMM & CLMM)
Let pool fee retention $\phi = 1 - f_{\text{pool}}$, and external fee fraction $c_{\text{ext}} = (f_{\text{cex}} + f_{\text{flash}})/10{,}000$.

- **Case A — Pool Cheap ($P_{\text{pool}} < P_{\text{cex}}$): Buy base on DEX ($\Delta y$ quote in), sell base on CEX.**
  Let $P_{\text{eff,sell}} = P_{\text{cex}}(1 - c_{\text{ext}})$. Profitable iff $P_{\text{pool}} < \phi P_{\text{eff,sell}}$.
  - **CPMM ($x \cdot y = k$):**
    $$\Delta y^* = \min\!\left(\frac{\sqrt{\phi x y P_{\text{eff,sell}}} - y}{\phi},\; N_{\max}\right), \qquad \Delta x = \frac{x \cdot \phi \Delta y^*}{y + \phi \Delta y^*}$$
  - **CLMM (active liquidity $L$, $s = \sqrt{P_{\text{pool}}} \in [s_l, s_u]$):**
    $$s'_{\text{cap}} = \min\!\left(\sqrt{\phi P_{\text{eff,sell}}},\; s_u\right), \qquad \Delta y^* = \min\!\left(\frac{L(s'_{\text{cap}} - s)}{\phi},\; N_{\max}\right)$$
    Recompute exact $s_{\text{final}} = s + \phi \Delta y^* / L$ and $\Delta x = L(1/s - 1/s_{\text{final}})$.
  - Exact gross arb profit (net of pool fee, CEX fee, flash fee): $\Pi_{\text{gross}} = \Delta x \cdot P_{\text{eff,sell}} - \Delta y^*$.

- **Case B — Pool Rich ($P_{\text{pool}} > P_{\text{cex}}$): Sell base on DEX ($\Delta x$ base in), buy base on CEX.**
  Let $P_{\text{eff,buy}} = P_{\text{cex}}(1 + c_{\text{ext}})$. Profitable iff $\phi P_{\text{pool}} > P_{\text{eff,buy}}$.
  - **CPMM:**
    $$\Delta x^* = \min\!\left(\frac{\sqrt{\phi x y / P_{\text{eff,buy}}} - x}{\phi},\; \frac{N_{\max}}{P_{\text{eff,buy}}}\right), \qquad \Delta y = \frac{y \cdot \phi \Delta x^*}{x + \phi \Delta x^*}$$
  - **CLMM:**
    $$s'_{\text{cap}} = \max\!\left(\sqrt{P_{\text{eff,buy}} / \phi},\; s_l\right), \qquad \Delta x^* = \min\!\left(\frac{L}{\phi}\left(\frac{1}{s'_{\text{cap}}} - \frac{1}{s}\right),\; \frac{N_{\max}}{P_{\text{eff,buy}}}\right)$$
    Recompute exact $s_{\text{final}} = (1/s + \phi \Delta x^* / L)^{-1}$ and $\Delta y = L(s - s_{\text{final}})$.
  - Exact gross arb profit: $\Pi_{\text{gross}} = \Delta y - \Delta x^* \cdot P_{\text{eff,buy}}$.

- **Zero-Capital Tip Cap & Net Profit:**
  $$\Pi_{\text{pre-tip}} = \Pi_{\text{gross}} - G_{\text{gas}}, \qquad \text{tip} = \min\!\left(\max\!\left(\Pi_{\text{pre-tip}} \cdot \frac{\text{tip\_share\_bps}}{10{,}000},\; \text{tip}_{\min}\right),\; \text{tip}_{\max}\right)$$
  $$\Pi_{\text{net}} = \Pi_{\text{pre-tip}} - \text{tip}, \qquad \text{CapitalRequired} = 0$$
  Action `EXECUTE_BACKRUN` iff $\Pi_{\text{net}} \ge \Pi_{\min,\text{usd}}$ AND $|\text{dislocation\_bp}| \ge d_{\min,\text{bp}}$.

---

## 3. H15 — Cross-Chain Bridge-Congestion Gap (`evaluate_h15_cross_chain_gap`)

### 3.1 Mechanism
Models executable two-venue price divergence on canonical tokens, stablecoins, and cross-builder-DEX twins (`dex_twins` #276: `xyz:` vs `io:`/`para:`) during bridge or margin-rebalance congestion.

### 3.2 Exact Math Specification
Given executable books $(B_A < A_A)$ and $(B_B < A_B)$, standing trailing basis $b_{\text{trail}}$ (bp), depth-capped notional $N = \min(N_{\text{target}}, \lambda D_A, \lambda D_B)$, bridge delay $T_{\text{min}}$ (minutes), variable bridge fee $f_{\text{bridge,bp}}$, fixed gas $F_{\text{fixed}}$, safety buffer $s_{\text{buf}}$, annual funding rate $r_{\text{ann}}$ (%), and dual-leg capital multiplier $M_{\text{cap}} \ge 1$ (default `2` for capital parked on both chains):

1. **Executable gross spread (no fills at mid):**
   $$g_{A \to B} = \frac{B_B - A_A}{A_A}\cdot 10{,}000 - b_{\text{trail}}, \qquad g_{B \to A} = \frac{B_A - A_B}{A_B}\cdot 10{,}000 + b_{\text{trail}}$$
   Select direction with $\max(g_{A \to B}, g_{B \to A})$.
2. **All-in per-event cost (bp):**
   $$c_{\text{rebal}} = f_{\text{bridge,bp}} + \frac{F_{\text{fixed}}}{N}\cdot 10{,}000 + s_{\text{buf}}, \qquad c_{\text{cap}} = M_{\text{cap}} \cdot (100 \cdot r_{\text{ann}}) \cdot \frac{T_{\text{min}}}{525{,}600}$$
   $$c_{\text{total}} = f_{A,\text{bp}} + f_{B,\text{bp}} + c_{\text{rebal}} + c_{\text{cap}}, \qquad \text{net\_spread\_bp} = g_{\text{best}} - c_{\text{total}}$$
3. **Annualized net return on deployed dual-leg capital:**
   $$\text{ROI}_{\text{ann}}(\%) = \frac{\text{net\_spread\_bp}}{100 \cdot M_{\text{cap}}} \cdot \frac{525{,}600}{\max(T_{\text{min}}, T_{\text{floor}})}$$
4. **Fail-closed gates:** Rejects immediately on `bridge_paused = True` (`REJECT_BRIDGE_PAUSED`), `bridge_delay_min > max_bridge_delay_min` (`REJECT_EXCESSIVE_CONGESTION`), `net_spread_bp <= 0` (`REJECT_NEGATIVE_EV`), or below minimum per-event/annualized bars.

---

## 4. H16 — Slow Prediction Markets (`evaluate_h16_slow_prediction_market`)

### 4.1 Mechanism & Strict Public-Source Gate
Compares real-time **strictly public official feeds** (NOAA ASOS weather stations, official sports play-by-play, certified results pages, official macro releases, on-chain finality) against lagging Polymarket/Kalshi binary orderbooks.

### 4.2 Exact Math Specification
1. **Hard Line 1 fail-closed gate:** Requires `source_visibility == "PUBLIC_OFFICIAL"` (exact match) AND `is_publicly_verifiable is True`. Any non-public, leaked, insider, rumor, or unverified source raises `MMSpeedHolesValidationError` immediately.
2. **Causal clocks & latency decay:**
   $$t_{\text{pub}} \le t_{\text{obs}} \le t_{\text{decision}}, \qquad t_{\text{decision}} - t_{\text{pub}} \le W_{\max}, \qquad t_{\text{book}} \le t_{\text{decision}}, \qquad t_{\text{decision}} - t_{\text{book}} \le A_{\max}$$
   $$\text{latency\_decay} = \frac{(t_{\text{decision}} - t_{\text{pub}}) + L_{\text{exec}}}{1000} \cdot \lambda_{\text{decay}}$$
3. **Net executable edge & fractional binary Kelly sizing:**
   $$c_{\text{YES}} = \text{yes\_ask} + f_{\text{venue}} + \text{slip}, \qquad e_{\text{YES}} = p_{\text{YES}} - c_{\text{YES}} - \text{latency\_decay}$$
   $$c_{\text{NO}} = \text{no\_ask} + f_{\text{venue}} + \text{slip}, \qquad e_{\text{NO}} = (1 - p_{\text{YES}}) - c_{\text{NO}} - \text{latency\_decay}$$
   Select higher edge side; if $e \ge e_{\min}$, $c < 1$, and ask liquidity $\ge L_{\min}$:
   $$f^* = \frac{e}{1 - c}, \qquad \text{size\_usd} = \left\lfloor \min\!\left(B \cdot k_f \cdot f^*,\; L_{\text{side}} \cdot \lambda_{\text{liq}},\; C_{\text{event}}\right) \right\rfloor_{\$0.01}$$
   $$\mathbb{E}[\text{NetProfit}] = \frac{\text{size\_usd}}{c} \cdot e$$

---

## 5. Data Contracts, Controls, Pass Bars & Verification Ladder

| Strategy | Data Contract & Max Staleness | Control Benchmark | Development / Shadow Pass Bar | Holdout / Scale Bar |
|---|---|---|---|---|
| **H3 (`xyz_mm`, `leadlag_mm`, `maker_46_243`)** | Public L2 BBO + trades + lead-venue mid (`<= 5s` quote age; causal markout `fill_ts <= markout_ts <= decision_ts`) | Quotes never pulled & randomly pulled at matched pull rate | `>= 7` days (or `>= 56` days for `maker_46_243`) at real latency (`10 ms` Tokyo); net P&L `> 0` with `t >= 2.0`, beats both controls (`paired t >= 2.0`), zero self-matches | Locked final third positive net at `1x` & `2x` maker fees (or target VIP tier); DSR `> 0.90` at firm `REGISTRY_TRIALS` |
| **H14 (Backrun Arb)** | Post-swap pool state + CEX mid (`<= 2s` age; observed trigger tx hash) | Random pool-state triggers & zero-tip baseline | `>= 7` days shadow bundle simulation: landed-first win rate `> 20%`, net profit after `1x` & `1.5x` tip/gas `> 0`, `>= 100` simulated bundles, zero revert-gas blowups | 7-day micro-live with capped hot wallet & rolling revert-gas circuit breaker; net realized profit `> 0` |
| **H15 (Cross-Chain / `dex_twins`)** | Dual-venue BBO + depth + bridge telemetry (`<= 30s` quote age per `MAX_BBO_AGE_MS`) | 30 random-side matched-timestamp controls | `>= 14` days recording (`>= 10` closed trades for `dex_twins`, `>= 30` for cross-chain); Sharpe `> 0.75`, positive 5 min late & at `2x` fees/bridge cost, beats control mean | Holdout Sharpe `> 0.50`, max DD `< 15%`, zero unhedged bridge-pause trap losses |
| **H16 (Slow Prediction Markets)** | Strictly `PUBLIC_OFFICIAL` feeds + Polymarket/Kalshi L2 book (`<= 10s` book age, `<= 30s` latency window) | Random-side & delayed (`+60s`) book entries at same fees | `>= 100` public events across `>= 14` days shadow; net ROI `> 0` at `1x` and `2x` venue fee + real execution latency; beats `+60s` delayed control (`t >= 2.0`); 100% `PUBLIC_OFFICIAL` audit log | Holdout net Sharpe `> 0.50`, positive at `2x` fees, zero non-public source violations |

### Causality & Determinism Proof Contracts
- **Lookahead Invariance (`prove_causality`):** Across 5 suffix perturbations (`truncate`, `shuffle`, `reverse`, `negate`, `perturb`) at every timeline cut $k \in [1, N-1]$, the length-prefixed SHA-256 (`prefix_sha256`) of frames `0..k-1` MUST match the baseline bit-for-bit.
- **Deterministic Snapshot (`snapshot_sha256`):** `build_mm_and_speed_holes_snapshot` emits a canonical sorted JSON SHA-256 verified in constant time via `verify_snapshot_sha256`, with zero floating-point values anywhere in the payload.

### Known Weaknesses
- **H3:** Queue priority uncertainty on tape without L3 order-ID cancellations; adverse selection accelerates during CEX disconnects or high-beta altcoin jumps.
- **H14:** Jito/PGA tip auctions can compress net margin toward zero in crowded pools; CEX hedge leg carries brief inventory leg risk if atomic on-chain settlement isn't paired with an immediate CEX hedge.
- **H15:** Tail bridge exploit or multi-hour pause risk during market panics can trap rebalance capital past expected `bridge_delay_min`.
- **H16:** Competing latency bots shorten repricing windows on major US sports/macro feeds; Polymarket/Kalshi cancel-replace race losses can reduce realized fill rate vs shadow quotes.
