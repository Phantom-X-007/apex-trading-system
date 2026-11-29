# Pending Research & Microstructure Spec: Information-Driven Clocks, Multi-Horizon Fill Markout, and Hyperliquid Cancel-Priority + Growth-Mode Advantage Pricer (Wave 31-C)

> **Governance note:** This is a pending Lane A research & mathematical specification for the main agent to review and merge into `docs/HL_EDGE.md` (with `apex/trials.py` incremented only by the owner/main agent). Agents never edit `docs/HL_EDGE.md` or `apex/trials.py`.
> **Execution boundary:** `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `THREE_PLANE_ISOLATED = True`. Zero `apex.live.*` imports, zero signing/order submission, zero network I/O, zero wall-clock reads, exact `decimal.Decimal` arithmetic.

---

## 1. Motivation & Problem Statement

Standard wall-clock bars (1m, 1h, 1d) oversample quiet sessions and undersample high-toxicity bursts, distorting heteroskedasticity, order-flow toxicity, and price-impact regressions. Prior APEX maker and fast-alpha trials failed primarily from **stale-quote adverse selection** and **base-tier taker fee drag**:

| Prior Study | Repo Reference | Observed Failure Mode | Structural Lever Modeled in Wave 31-C |
| :--- | :--- | :--- | :--- |
| `hour_season` | `apex/hour_season.py` (Cluster 241) | Gross UTC-hour seasonal drift eroded by `4.5 bp`/side base taker fees (`9.0 bp` RT). | Passive ALO maker execution (`1.50 bp` base, `1.275 bp` Silver, `0.00 bp` Tier 4, `-0.10..-0.30 bp` MM rebates) + exact net-of-fee breakeven flip analysis. |
| `lead_lag` | `apex/lead_lag.py`, `apex/lead_lag_maker_study.py` (Cluster 243) | Gross Sharpe `+0.565` (2020–23) wiped out (`-0.007`) at `4.5 bp`/side taker fees; resting fills need adverse-selection defense. | ALO fee tiers + Spot `2x` weighted-volume multiplier + Hyperliquid Cancel-Priority protection. |
| `xyz_mm` | `apex/xyz_mm.py`, `docs/pending/hl_mm_engine.md` (Cluster 274) | Lost `-1.73 bp/$` on 74 HIP-3 growth-mode markets when re-quoting every `5 s` (`~1.9 bp` 30 s adverse selection vs `0.30 bp` growth maker fee). | Sub-block Hyperliquid Cancel-Priority defense slashing adverse selection + explicit HIP-3 Growth Mode (`90%` fee & rate-limit reduction: `0.30/0.90 bp` vs `3.00/9.00 bp` standard). |

Wave 31-C builds the pure-Python exact-`Decimal` microstructure layer (`apex/microstructure_clock_markout_engine.py`) bridging alpha generation, toxicity-aware market making, and O2 liquidation-cascade handoff (`apex/liq_desk/cascade_and_radar.py`).

---

## 2. Pillar 1: Information-Driven Event Clocks (`InformationBarAggregator`)

### 2.1 Trade Classification & Clock Domains
Each incoming public trade tick $i \in \{0, 1, \dots, N-1\}$ carries exchange event time $t_i^{\text{exch}}$ (`ts_ms`), optional receipt time $t_i^{\text{recv}}$ (`recv_ts_ms >= ts_ms`), strictly positive price $p_i > 0$, strictly positive base quantity $q_i > 0$, notional $d_i = p_i q_i$, and aggressor sign $b_i \in \{-1, +1\}$:
- If `aggressor_side` is provided (`BUY` $\to +1$, `SELL` $\to -1$), use it directly.
- Otherwise apply the causal López de Prado **Tick Rule**:
  $$b_i = \begin{cases} +1 & \text{if } p_i > p_{i-1} \\ -1 & \text{if } p_i < p_{i-1} \\ b_{i-1} & \text{if } p_i = p_{i-1} \end{cases}$$
  seeded with $b_0 = +1$.
- Exchange timestamps must be monotonically non-decreasing ($t_i^{\text{exch}} \ge t_{i-1}^{\text{exch}}$). A bar's causal availability timestamp is $t_k^{\text{avail}} = \max_{i \in \text{bar } k} (t_i^{\text{recv}} \text{ or } t_i^{\text{exch}})$.

### 2.2 Three Information Clocks (Exact Conservation)
Let bar $k$ accumulate ticks from `open_tick_index` through `close_tick_index`:
1. **Volume Bars (`VOLUME`):** Close bar $k$ at the first tick where cumulative base volume $V_k = \sum_{i \in k} q_i \ge \tau_{V,k}$.
2. **Dollar Bars (`DOLLAR`):** Close bar $k$ at the first tick where cumulative notional $D_k = \sum_{i \in k} p_i q_i \ge \tau_{D,k}$.
3. **Tick-Imbalance Bars (`TICK_IMBALANCE`, López de Prado Ch. 2.3.2):**
   - Maintain pre-bar causal EWMAs from completed bars $0, \dots, k-1$:
     - Expected bar tick length $\hat{T}_k = E_{k-1}[T] \in [T_{\min}, T_{\max}]$ (span $S_T$, $\alpha_T = \frac{2}{S_T + 1}$).
     - Expected signed tick direction $\hat{\mu}_{b,k} = E_{k-1}[b_t] = 2 \hat{P}_{k-1}[b_t = +1] - 1$ (span $S_b$, $\alpha_b = \frac{2}{S_b + 1}$).
   - Threshold fixed **before** bar $k$ begins (strictly causal):
     $$\tau_{\text{TIB},k} = \max\!\left(\tau_{\min},\; \hat{T}_k \cdot \max(|\hat{\mu}_{b,k}|,\; \mu_{\min})\right)$$
   - Close bar $k$ at the first tick where $|\theta_k| = \left|\sum_{i \in k} b_i\right| \ge \tau_{\text{TIB},k}$.
   - **After** bar $k$ closes with length $T_k$ and mean sign $\bar{b}_k = \theta_k / T_k$, update for bar $k+1$:
     $$\hat{T}_{k+1} = (1 - \alpha_T)\,\hat{T}_k + \alpha_T\,T_k, \qquad \hat{\mu}_{b,k+1} = (1 - \alpha_b)\,\hat{\mu}_{b,k} + \alpha_b\,\bar{b}_k$$

**Exact Decimal Conservation Invariants:**
Because every tick is assigned atomically to either a completed bar or the active open accumulator:
$$\sum_{k} V_k + V_{\text{pending}} = \sum_{i=0}^{N-1} q_i, \qquad \sum_{k} D_k + D_{\text{pending}} = \sum_{i=0}^{N-1} p_i q_i, \qquad \sum_{k} T_k + T_{\text{pending}} = N$$
with exact buy/sell split conservation ($V_{\text{buy}} + V_{\text{sell}} = V$, $D_{\text{buy}} + D_{\text{sell}} = D$) to zero Decimal ULP error.

### 2.3 Bar Microstructure Metrics: Signed OFI, Volume-Synchronized VPIN & Kyle's $\lambda$
- **Signed Order-Flow Imbalance:**
  $$\text{OFI}_k = \frac{V_{\text{buy},k} - V_{\text{sell},k}}{V_{\text{buy},k} + V_{\text{sell},k}} \in [-1, 1], \qquad \text{DollarFlow}_k = D_{\text{buy},k} - D_{\text{sell},k}, \qquad \text{DollarOFI}_k = \frac{D_{\text{buy},k} - D_{\text{sell},k}}{D_k} \in [-1, 1]$$
- **Volume-Synchronized VPIN (Easley, López de Prado, O'Hara 2012):**
  Incoming trades fill fixed-size volume buckets $V_B$ (splitting trades across bucket boundaries proportionally in exact `Decimal` so every completed bucket $m$ satisfies $V_m^{\text{buy}} + V_m^{\text{sell}} = V_B$ and $\sum_m V_m + V_{\text{open}} = \sum q_i$ exactly). Over the trailing $n$ completed buckets:
  $$\text{VPIN}_t = \frac{\sum_{m=t-n+1}^{t} |V_m^{\text{buy}} - V_m^{\text{sell}}|}{n \cdot V_B} \in [0, 1]$$
  During one-sided informed directional sweeps, $|V_m^{\text{buy}} - V_m^{\text{sell}}| \to V_B$, causing $\text{VPIN}_t \to 1$ ahead of time-clock bar closes.
- **Causal Streaming Kyle's $\lambda$ (Kyle 1985):**
  For completed bar $k$, define reference price $p_{\text{ref},k} = p_{\text{close},k-1}$ ($k \ge 1$) or $p_{\text{open},0}$ ($k = 0$), price change $\Delta p_k = p_{\text{close},k} - p_{\text{ref},k}$, return $y_k = \frac{\Delta p_k}{p_{\text{ref},k}} \cdot 10^4$ (bp), and signed dollar flow in millions $x_k = \text{DollarFlow}_k / 10^6$. Over a rolling causal window $W$ of completed bars (minimum $W_{\min}$ bars, failing gracefully to `None` when $\sum x_j^2 = 0$):
  $$\hat{\lambda}_{\text{bp/\$1M},k} = \frac{\sum_{j=k-W+1}^{k} x_j y_j}{\sum_{j=k-W+1}^{k} x_j^2}, \qquad \hat{\lambda}_{\text{px/\$},k} = \frac{\sum_{j=k-W+1}^{k} \text{DollarFlow}_j \cdot \Delta p_j}{\sum_{j=k-W+1}^{k} \text{DollarFlow}_j^2}$$
  This estimator is strictly causal, linear in price impact, inversely linear in liquidity depth, and remains well-defined even under uniform one-way cascades.

---

## 3. Pillar 2: Multi-Horizon Fill Markout Curve & Flow-Toxicity Classifier (`MarkoutCurveAnalyzer`)

### 3.1 Exact 7-Horizon Markout Accounting Identity
Fills are evaluated across 7 canonical horizons:
$$h \in \{10\text{ ms},\; 100\text{ ms},\; 1\text{ s},\; 10\text{ s},\; 60\text{ s},\; 300\text{ s},\; 3600\text{ s}\}$$
When `now_ms` is supplied, horizon $h$ is observable **only** if $t_{\text{exec}} + h \le t_{\text{now}}$ (strict causality).

For fill $i$ with side sign $s_i \in \{+1\text{ (BUY)}, -1\text{ (SELL)}\}$, quantity $q_i > 0$, execution price $P_i > 0$, arrival mid $M_{0,i} > 0$, arrival notional $N_i = q_i M_{0,i}$, fee rate $f_i$ (bp; negative = maker rebate), and post-fill mid $M_{h,i} > 0$:
- **Gross Spread Capture:**
  $$\text{GrossUSD}_i = q_i s_i (M_{0,i} - P_i)$$
- **Adverse Selection (Markout Cost at horizon $h$):**
  $$\text{AdverseUSD}_i(h) = q_i s_i (M_{0,i} - M_{h,i})$$
- **Realized Spread (Pre-Fee Markout PnL at horizon $h$):**
  $$\text{RealizedUSD}_i(h) = q_i s_i (M_{h,i} - P_i)$$
- **Exact Algebraic Identity (holds per fill and aggregated over any set of fills with 0 ULP error):**
  $$\text{GrossUSD}_i \equiv \text{RealizedUSD}_i(h) + \text{AdverseUSD}_i(h)$$
  In basis points of arrival notional $N = \sum_i N_i$:
  $$\text{GrossBP} = Q_{\text{bp}}\!\left(\frac{\sum \text{GrossUSD}_i}{N} \cdot 10^4\right), \quad \text{AdverseBP}(h) = Q_{\text{bp}}\!\left(\frac{\sum \text{AdverseUSD}_i(h)}{N} \cdot 10^4\right), \quad \text{RealizedBP}(h) = \text{GrossBP} - \text{AdverseBP}(h)$$
  so $\text{GrossBP} \equiv \text{RealizedBP}(h) + \text{AdverseBP}(h)$ holds **identically in exact `Decimal`** across all 7 horizons.
- **Net PnL After Fees/Rebates:**
  $$\text{FeeUSD}_i = \frac{q_i P_i f_i}{10^4}, \qquad \text{NetPnLUSD}_i(h) = \text{RealizedUSD}_i(h) - \text{FeeUSD}_i$$
  When $f_i < 0$ (maker rebate), $\text{FeeUSD}_i < 0$ adds to net PnL.

### 3.2 Four-Regime Live Order-Flow Toxicity Classification
Combining fast/slow markout adverse selection with VPIN, signed OFI, and lead-lag velocity:

| Regime | Microstructure Signature | ALO Quoting Action | Spread Multiplier | O2 Handoff |
| :--- | :--- | :--- | :---: | :---: |
| `CASCADE_ONE_WAY` | `VPIN >= 0.75` & `|OFI| >= 0.65`, OR persistent extreme adverse markout (`AS_1s >= 8 bp` & `AS_60s >= 15 bp`), OR `VPIN >= 0.85` with positive AS. | `STEP_ASIDE_FEED_O2_CASCADE` (`pull_quotes = True`) | `0` (halted) | `feed_o2_cascade_follow = True` (`UP`/`DOWN`) |
| `TOXIC_LATENCY_ARB` | Fast adverse markout `AS_fast >= 2.5 bp`, OR `AS_fast >= GrossSpread` (realized spread $\le 0$), OR `VPIN >= 0.55`, OR `|lead_lag_velocity| >= 15 bp/s`. | `WIDEN_SKEW_PULL_STALE` (`pull_quotes = True`) | `1.75` | `False` |
| `BENIGN_RETAIL` | Positive realized spread, low fast adverse selection (`AS_fast <= 0.5 bp` or `<= 0.35 * GrossSpread`), `VPIN <= 0.30`, `|OFI| <= 0.35`. | `TIGHTEN_ALO_HARVEST_REBATE` (`pull_quotes = False`) | `0.80` | `False` |
| `BALANCED_TWO_SIDED` | Intermediate healthy two-sided order flow. | `STANDARD_TWO_SIDED_ALO` (`pull_quotes = False`) | `1.00` | `False` |

---

## 4. Pillar 3: Hyperliquid Cancel-Priority & Fee-Tier Advantage Pricer (`HyperliquidMicrostructurePricer`)

### 4.1 Hyperliquid Cancel-Priority Free-Cancel Option Value
Inside every HyperCore block (interval $B_{\text{hl}} \approx 200\text{ ms}$, `docs/pending/hl_mm_engine.md`), **cancels and ALO post-only actions execute strictly ahead of incoming takers**, including priority-tipped takers.

Let:
- $v \ge 0$ = Binance/Coinbase lead-lag velocity (`lead_lag_velocity_bp_s`, bp/s),
- $\ell_c \ge 0$ = local round-trip cancel latency (`lat_cancel_ms`, ms),
- $\ell_t > 0$ = competing latency-arb taker latency (`taker_latency_ms`, ms),
- $Q_{\text{depth}} \ge 0$ = resting queue depth ahead of us (USD), and $\lambda_{\text{sweep}} > 0$ = toxic sweep rate (USD/s), yielding queue shield time $t_{\text{queue}} = 1000 \cdot Q_{\text{depth}} / \lambda_{\text{sweep}}$ (ms),
- $p_{\text{toxic}} \in [0, 1]$ = informed arrival share.

Define the unprotected toxic impulse loss and effective defense windows:
$$L_{\text{toxic}} = p_{\text{toxic}} \cdot v \cdot \frac{B_{\text{hl}} + \ell_t}{1000} \text{ (bp)}$$
$$W_{\text{HL}} = B_{\text{hl}} + \ell_t + t_{\text{queue}}, \qquad W_{\text{FIFO}} = \ell_t + t_{\text{queue}} < W_{\text{HL}}$$
Cancel survival probabilities:
$$P_{\text{HL}}(\ell_c) = \exp\!\left(-\frac{\ell_c}{W_{\text{HL}}}\right), \qquad P_{\text{FIFO}}(\ell_c) = \frac{W_{\text{FIFO}}}{W_{\text{HL}}}\exp\!\left(-\frac{\ell_c}{W_{\text{FIFO}}}\right)$$
Then:
- **Free-Cancel Option Value (bp):** $V_{\text{opt,HL}}(\ell_c) = L_{\text{toxic}} \cdot P_{\text{HL}}(\ell_c)$
- **Pure Cancel-Priority Structural Edge over FIFO (bp):** $\Delta V_{\text{prio}}(\ell_c) = L_{\text{toxic}} \cdot \left(P_{\text{HL}}(\ell_c) - P_{\text{FIFO}}(\ell_c)\right)$
- **Residual Unprotected Adverse Selection (bp):** $L_{\text{res}}(\ell_c) = L_{\text{toxic}} \cdot \left(1 - P_{\text{HL}}(\ell_c)\right)$

**Monotonicity Proof:** Let $a = 1/W_{\text{HL}} < b = 1/W_{\text{FIFO}}$. Then:
$$\frac{\partial V_{\text{opt,HL}}}{\partial \ell_c} = -a L_{\text{toxic}} e^{-a\ell_c} < 0, \qquad \frac{\partial \Delta V_{\text{prio}}}{\partial \ell_c} = a L_{\text{toxic}} \left(e^{-b\ell_c} - e^{-a\ell_c}\right) < 0 \quad \forall \ell_c > 0$$
Both total cancel option value AND incremental cancel-priority edge over FIFO are **strictly positive** for $v > 0$ and **strictly monotonically decreasing in `lat_cancel_ms`**, strictly increasing in `lead_lag_velocity_bp_s`, and strictly increasing in `queue_depth_usd`.

### 4.2 Avellaneda-Stoikov + Inventory-Skewed ALO Quote Offsets
With short-horizon volatility $\sigma_{\text{bp}}$ (bp/$\sqrt{\text{s}}$), risk aversion $\gamma > 0$, arrival decay $\kappa > 0$, horizon $\tau > 0$, signed inventory fraction $q \in [-1, 1]$, signed lead velocity $v_s$, and effective maker fee $f_m$ (negative for rebate):
$$r_{\text{offset,bp}} = -q \gamma \sigma_{\text{bp}}^2 \tau + \beta_{\text{lead}} v_s \frac{\ell_c}{1000}$$
$$\delta_{\text{AS,bp}} = \frac{1}{2}\gamma \sigma_{\text{bp}}^2 \tau + \frac{1}{\gamma}\ln\!\left(1 + \frac{\gamma}{\kappa}\right)$$
$$\delta_{\text{eff,bp}} = \max\!\left(\delta_{\text{tick,bp}},\; (\delta_{\text{AS,bp}} + L_{\text{res}}) \cdot m_{\text{regime}} + f_m\right)$$
$$\text{bid\_offset\_bp} = \delta_{\text{eff,bp}} - r_{\text{offset,bp}}, \qquad \text{ask\_offset\_bp} = \delta_{\text{eff,bp}} + r_{\text{offset,bp}}$$
Post-only (`ALO`) prices are rounded strictly outward to `tick_size` and clamped strictly inside the non-crossing boundary (`alo_bid_px <= best_ask - tick`, `alo_ask_px >= best_bid + tick`, guaranteeing `alo_bid_px < alo_ask_px`).

### 4.3 Hyperliquid Fee Tiers, HIP-3 Growth Mode (`90%` Reduction) & Spot `2x` Multiplier
- **Spot `2x` Weighted Volume Multiplier (`STRUCTURE_MAP.md` §4.1):**
  $$V_{\text{weighted,14d}} = V_{\text{perp,14d}} + 2 \cdot V_{\text{spot,14d}}$$
- **Core Perp Schedule (`-0.003%` to `+0.015%` maker = `-0.30 bp` to `+1.50 bp`):**
  - Base Tier 0 (`<$5M`): `+1.50 bp` M / `+4.50 bp` T *(repo-verified in `GROUND_TRUTH.md` §1.1)*.
  - Volume Tiers 1–6 (`$5M`, `$25M`, `$100M`, `$500M`, `$2B`, `$7B` 14d weighted vol): maker steps `+1.20 -> +0.80 -> +0.40 -> 0.00 -> 0.00 -> 0.00 bp`, taker steps `4.00 -> 3.50 -> 3.00 -> 2.80 -> 2.60 -> 2.40 bp` *(modeled from `STRUCTURE_MAP.md` §4.1, flagged `tier_schedule_verified_in_live_code = False`)*.
  - Continuous Maker Rebates: `MM1 (>0.5% share) = -0.10 bp (-0.001%)`, `MM2 (>1.5%) = -0.20 bp (-0.002%)`, `MM3 (>3.0%) = -0.30 bp (-0.003%)`.
  - HYPE Staking Discounts (`Wood -5%`, `Bronze -10%`, `Silver -15%`, `Gold -20%`, `Platinum -30%`, `Diamond -40%`) apply strictly to positive fees (never shrinking rebates).
- **HIP-3 Growth Mode (`90%` Fee & Rate-Limit Reduction):**
  - Standard HIP-3 builder base tier: `3.00 bp` M / `9.00 bp` T (`2x` Core base, repo-verified `hl_xyz.py:34`).
  - Growth Mode ON (`growth_mode = True`): multiplies fees AND rate-limit action weight by `0.10` (`90%` reduction $\implies$ `0.30 bp` M / `0.90 bp` T base, `10x` effective rate-limit headroom).
  - Risk warning: deployers can disable Growth Mode after a 30-day cooldown, causing an instant `10x` fee jump (`xyz:GOLD` precedent).

### 4.4 Net-of-Fee Strategy Breakeven Thresholds
For any strategy with gross edge $e_{\text{gross}}$, funding carry $e_{\text{fund}}$, base adverse/slippage cost $c_{\text{base}}$, maker fill share $w_m$, and cancel-priority capture share $\rho_c$:
$$f_{\text{eff}} = w_m f_{\text{maker}} + (1 - w_m) f_{\text{taker}}, \qquad c_{\text{exec}} = \max\!\left(0,\; c_{\text{base}} - w_m \rho_c V_{\text{opt,HL}}\right)$$
$$f_{\text{BE}} = e_{\text{gross}} + e_{\text{fund}} - c_{\text{exec}}, \qquad e_{\text{net}} = f_{\text{BE}} - f_{\text{eff}}$$
The strategy flips mathematically net-positive iff $f_{\text{eff}} < f_{\text{BE}}$ ($e_{\text{net}} > 0$). For `hour_season`, `lead_lag`, and `xyz_mm`, the engine computes exact breakeven fees, minimum unlocking HL tier, and exact required 14-day spot-only volume (halved via the `2x` multiplier).

---

## 5. Causal Proof & Verification Criteria

1. **`prefix_sha256` Causality (`verify_information_clock_causality`):** Across all three bar clocks (`VOLUME`, `DOLLAR`, `TICK_IMBALANCE`), truncating, shuffling, reversing, or shocking ticks strictly after cut index $c$ leaves the SHA-256 digest of all bars closed at `close_tick_index < c` (including OHLCV, VWAP, signed OFI, adaptive TIB thresholds, VPIN, and Kyle's $\lambda$) **bit-for-bit identical**, while post-cut outputs strictly change (non-vacuity).
2. **Exact Conservation & Accounting:** Zero Decimal drift on bar/VPIN volume & dollar conservation and on the 7-horizon markout identity `gross_spread == realized_spread + adverse_selection`.
3. **Fail-Closed Validation & Viewer Safety:** Reject `float`, `bool`, `NaN`, `Infinity`, negative/zero prices or quantities, non-monotonic clocks, lookahead horizons, and secret/wallet/customer keys. Viewer snapshots contain zero secrets or raw `0x` addresses.
4. **Controls & Holdout Discipline (for future real-tape evaluation):** Any future live-tape validation of these signals against `data/fullrate/hl` or `data/hl/tape` must register its trial count update in `docs/HL_EDGE.md` / `apex/trials.py` (never edited here), use `apex.trials.REGISTRY_TRIALS` for DSR, open holdout once via `apex.validation.holdout.open_once`, and compare against random-pull and fixed-time-bar controls.
