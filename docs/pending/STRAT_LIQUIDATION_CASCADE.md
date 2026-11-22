# DRAFT Pre-Registration: `liquidation_cascade` — Liquidation Cascade & OI/Funding Reflexivity Engine

**Status:** DRAFT pre-registration ONLY. Written in `docs/pending/` per `docs/GROUND_TRUTH.md` §5 BEFORE any execution on real Hyperliquid/Binance market data. **NOT merged into `docs/HL_EDGE.md`; `apex/trials.py` (`REGISTRY_TRIALS = 320`) unchanged; ZERO live/testnet capital authorized.**

---

## 1. Pre-Registration Hypothesis & Economic Mechanism

### 1.1 Core Hypothesis
Perpetual futures liquidation cascades on 24/7 crypto venues (Hyperliquid, Binance USD-M) produce predictable, non-random short-horizon mean reversion **only when the price dislocation is caused by forced leverage deleveraging (collapsing Open Interest) rather than informed fundamental repricing (rising Open Interest)**, and **only after top-of-book liquidity begins to normalize**.

Specifically, we test the joint hypothesis that a strictly causal, hourly closed-bar regime engine combining:
1. **Pre-cascade leverage crowding detection** (expanded base-unit Open Interest + extreme hourly funding),
2. **Mechanical liquidation flush confirmation** (sharp price shock + forced OI contraction + volume sweep),
3. **Hard toxicity veto** (refusing contrarian knife-catching or breakout-fading whenever OI is expanding during a sharp price shock), and
4. **Bid-ask spread normalization gating + inverse-volatility bounded sizing** (mainnet pilot caps: `|w_i| <= 0.05`, gross `<= 2.0`),

delivers positive risk-adjusted net returns after Hyperliquid-realistic taker fees, 3x cascade-widened spread/slippage, and hourly funding settlement, while surviving 1-bar execution delay, 2x cost stress, and shuffled-label null controls.

### 1.2 Why Leveraged Crowding Builds Reflexive Fragility
- Perpetual contracts carry no expiry; directional leverage is kept anchored to spot via periodic funding transfers (`docs/GROUND_TRUTH.md` §1.1: hourly on Hyperliquid, base interest floor `0.00125 %/h` = `10.95 %/yr`, cap `±4 %/h`).
- When speculators crowd into one side (e.g., leveraged longs), **base-unit Open Interest (`OI`)** expands materially above its trailing 7-day distribution (`oi_buildup_z >= 1.5`) while **hourly funding** rises well above its trailing baseline and venue floor (`funding_z >= 1.5`, `funding_1h >= 2.5e-5`).
- Crowding creates a nonlinear fragility pocket: marginal entrants hold thin collateral cushions, cumulative funding erodes their margin every hour, and forced liquidation levels cluster densely just below the mark price (for crowded longs) or just above it (for crowded shorts).
- While crowded but not yet liquidating (`CROWDED_LONG` / `CROWDED_SHORT`), taking a small, strictly bounded contrarian carry lean collects elevated hourly funding from the crowded counterparty without taking large directional jump risk.

### 1.3 Why Forced Liquidations Overshoot Fundamental Value
- Once a catalyst breaches the dense cluster of maintenance-margin levels, the venue liquidation engine (and backstop vault / HLP) emits price-insensitive forced market/IOC orders to close insolvent positions.
- Because these orders are **balance-sheet forced** rather than information-driven, market makers absorb the toxic-looking inventory imbalance only by widening quotes (3x–10x normal spread) and demanding a temporary price concession below fundamental value.
- Once the weak leveraged cohort is flushed out — **observable directly in real time as a sharp contraction in base-unit Open Interest (`oi_drop_z >= 2.0`) paired with a volume spike (`volume_spike_z >= 1.5`)** — forced selling exhausts. As market-maker quotes re-tighten (spread normalizes), inventory mean-reversion pushes price back toward equilibrium (`LONG_FLUSH_REBOUND` / `SHORT_SQUEEZE_FADE`).

### 1.4 Separating Toxic Informed Crashes from Mechanical Liquidation Flushes
Naive cascade-fading rules (buying every sharp price drop + volume spike) fail catastrophically during fundamental solvency events, exploits, depegs, or delisting cascades. The microstructure difference is directly observable in Open Interest:
- **Mechanical Liquidation Flush:** Price plunges (`price_shock_z <= -z_price_shock`) AND **base-unit OI drops sharply** (`Δln(OI) < 0`, `oi_drop_z >= +z_oi_drop`). Positions are being *destroyed*, exhausting the forced flow.
- **Toxic Informed Crash (`TOXIC_CONTINUATION`):** Price plunges (`price_shock_z <= -z_price_shock`) while **base-unit OI rises** (`Δln(OI) > 0`, `oi_drop_z < 0`) — or fails to flush during an extreme dislocation (`|price_shock_z| >= 1.5 * z_price_shock` and `oi_drop_z < 0.5 * z_oi_drop`). Fresh informed short sellers are actively initiating new positions into the decline.
- **Toxicity Veto (Hard Safety Invariant):** Under `TOXIC_CONTINUATION`, contrarian rebound/fade targets are **strictly vetoed to `0.0`** and any active post-flush rebound hold is immediately cancelled. The engine never catches a falling knife while OI is rising, and symmetrically never shorts an informed breakout while OI is rising.

### 1.5 Counterparty & Capacity
- **Counterparty:** Over-leveraged directional retail/momentum perp traders paying extreme funding before cascades and crossing the spread via forced liquidations during deleveraging flushes.
- **Capacity:** Event-driven liquidity provision on Hyperliquid liquid perps (top 50 by trailing volume). Mainnet pilot caps (`max_coin = 0.05`, `max_gross = 2.0`) keep single-coin tickets well inside top-of-book depth even on mid-cap perps.

---

## 2. Mathematical Specification

### 2.1 Clock, Bar Labels, Units & Sign Conventions (`docs/GROUND_TRUTH.md` §1.1 & §2)
- **Clock:** Naive UTC hourly bars (`freq="1h"`). Bar labelled `t` spans `[t, t + 1h)` and closes at `t + 1h`.
- **Closed-bar causality:** All features and signals indexed at `t` use **strictly closed-bar data `<= t`** (known at `t + 1h`). No forming bars, no forward fills from future timestamps, no `bfill()`.
- **Inputs (aligned `T × N` panels, `T` hourly timestamps, `N` coins):**
  - `close[t, i]` ($P_{i,t} > 0$): closing price at `t + 1h` (USD). Missing/delisted values are `NaN` or `<= 0`.
  - `oi[t, i]` ($\text{OI}_{i,t} > 0$): **base-asset contract Open Interest** (coins/contracts, matching Hyperliquid `ctx.oi` in `docs/GROUND_TRUTH.md` §3). **CRITICAL UNIT RULE:** Do **not** pass USD notional OI (`oi_base * price`), because a `-10%` price drop with zero closed contracts would mechanically drop USD OI by `-10%` and fabricate a fake liquidation flush!
  - `funding_1h[t, i]` ($f_{i,t}$): hourly funding rate settled at `t + 1h` (dimensionless decimal per hour, e.g., `1.25e-5` = `0.00125 %/h`). **Sign convention:** positive $f_{i,t}$ means **longs pay** $f_{i,t} \times \text{notional}$ and **shorts receive**.
  - `volume[t, i]` ($V_{i,t} \ge 0$): hourly traded volume over `[t, t + 1h)` (log-z-score is scale-invariant across base or USD volume).
  - `spread_bp[t, i]` ($s_{i,t} \ge 0$, optional): observed top-of-book bid-ask spread at `t + 1h` in basis points ($10^4 \cdot (\text{ask} - \text{bid}) / \text{mid}$).

### 2.2 Strictly Causal Crowding & Flush State (`compute_crowding_state`)
Let lookback $W = 168$ hours (7 days), minimum periods $m = \min(W, \max(12, \lfloor W / 4 \rfloor))$, and pre-flush crowding memory $M = 12$ hours. To prevent extreme cascade bars from contaminating their own z-score denominators, all baseline moments $\mu^{\text{prev}}_t(x)$ and $\sigma^{\text{prev}}_t(x)$ are computed over the **strictly lagged trailing window** $[t - W, \dots, t - 1]$:

1. **Log-return, Volatility, and Price Shock Z-Score:**
   $$r_{i,t} = \ln\!\left(\frac{P_{i,t}}{P_{i,t-1}}\right), \qquad \sigma^{\text{prev}}_{i,t} = \text{std}(r_{i,\, t-W..t-1}), \qquad \sigma^{\text{size}}_{i,t} = \text{std}(r_{i,\, t-W+1..t})$$
   $$z^{\text{px}}_{i,t} = \frac{r_{i,t} - \mu(r_{i,\, t-W..t-1})}{\sigma^{\text{prev}}_{i,t} + \epsilon_r}, \qquad \epsilon_r = 10^{-4}$$
   - Sign: $z^{\text{px}} \ll 0$ = crash; $z^{\text{px}} \gg 0$ = upward spike/squeeze.

2. **OI Buildup & Forced Liquidation Drop Z-Scores:**
   $$\Delta \ln \text{OI}_{i,t} = \ln\!\left(\frac{\text{OI}_{i,t}}{\text{OI}_{i,t-1}}\right), \qquad d^{\text{oi}}_{i,t} = -\Delta \ln \text{OI}_{i,t}$$
   $$z^{\text{oi\_build}}_{i,t} = \frac{\ln \text{OI}_{i,t} - \mu(\ln \text{OI}_{i,\, t-W..t-1})}{\text{std}(\ln \text{OI}_{i,\, t-W..t-1}) + \epsilon_{\text{oi}}}, \qquad \epsilon_{\text{oi}} = 10^{-3}$$
   $$z^{\text{oi\_drop}}_{i,t} = \frac{d^{\text{oi}}_{i,t} - \mu(d^{\text{oi}}_{i,\, t-W..t-1})}{\text{std}(d^{\text{oi}}_{i,\, t-W..t-1}) + \epsilon_{\text{oi\_chg}}}, \qquad \epsilon_{\text{oi\_chg}} = 10^{-3}$$
   - Sign: $z^{\text{oi\_build}} \gg 0$ = elevated leverage buildup; $z^{\text{oi\_drop}} \gg 0$ = forced OI liquidation flush; $z^{\text{oi\_drop}} < 0$ (and $\Delta \ln \text{OI} > 0$) = fresh positions opening.

3. **Funding Extremity Z-Score:**
   $$z^{\text{fund}}_{i,t} = \frac{f_{i,t} - \mu(f_{i,\, t-W..t-1})}{\text{std}(f_{i,\, t-W..t-1}) + \epsilon_f}, \qquad \epsilon_f = 2.5 \times 10^{-5}$$
   - $\epsilon_f = 2 \times \text{HL\_FUNDING\_FLOOR\_1H}$ prevents numerical explosion when funding sits flat at Hyperliquid's `1.25e-5 / h` floor.

4. **Volume Spike Z-Score (Scale-Invariant):**
   $$z^{\text{vol}}_{i,t} = \frac{\ln V_{i,t} - \mu(\ln V_{i,\, t-W..t-1})}{\text{std}(\ln V_{i,\, t-W..t-1}) + \epsilon_v}, \qquad \epsilon_v = 10^{-2}$$

5. **Composite Flush Intensity & Pre-Flush Crowding Memory (strictly $\le t - 1$):**
   $$I^{\text{long\_flush}}_{i,t} = \sqrt{\max(z^{\text{oi\_drop}}_{i,t}, 0)\cdot\max(-z^{\text{px}}_{i,t}, 0)}\cdot \left(1 + 0.25\cdot\text{clip}(z^{\text{vol}}_{i,t}, 0, 6)\right)\cdot \mathbf{1}_{z^{\text{vol}}_{i,t} > 0}$$
   $$I^{\text{short\_flush}}_{i,t} = \sqrt{\max(z^{\text{oi\_drop}}_{i,t}, 0)\cdot\max(z^{\text{px}}_{i,t}, 0)}\cdot \left(1 + 0.25\cdot\text{clip}(z^{\text{vol}}_{i,t}, 0, 6)\right)\cdot \mathbf{1}_{z^{\text{vol}}_{i,t} > 0}$$
   $$I^{\text{flush}}_{i,t} = I^{\text{long\_flush}}_{i,t} - I^{\text{short\_flush}}_{i,t}$$
   $$\text{pre\_oi\_buildup\_z}_{i,t} = \max_{k \in [1, M]} z^{\text{oi\_build}}_{i, t-k}, \qquad \text{pre\_funding\_pos\_z}_{i,t} = \max_{k \in [1, M]} z^{\text{fund}}_{i, t-k}, \qquad \text{pre\_funding\_neg\_z}_{i,t} = \min_{k \in [1, M]} z^{\text{fund}}_{i, t-k}$$
   Evaluating crowding over $[t - M, t - 1]$ avoids missing large flushes whose own OI liquidation resets $z^{\text{oi\_build}}_{i,t}$ back toward zero by bar close.

### 2.3 Regime Classification, Toxicity Veto & Spread Normalization (`cascade_signals`)
Default pre-registered parameters (`CascadeConfig`):
- $z_{\text{crowd\_oi}} = 1.5$, $z_{\text{crowd\_fund}} = 1.5$, $f_{\min} = 2.5 \times 10^{-5}/\text{h}$
- $z_{\text{px}} = 2.0$, $z_{\text{oi\_drop}} = 2.0$, $z_{\text{vol}} = 1.5$, $z_{\text{toxic\_rise}} = 0.5$
- Rebound hold decay horizon $H = 6$ hours; crowding carry lean multiplier $\lambda_{\text{crowd}} = 0.30$
- Spread normalization gate (when `spread_bp` is supplied): entry blocked while $s_{i,t} > 25\text{ bp}$ OR $s_{i,t} / \max(\text{median}(s_{i,\, t-W..t-1}), 1.0) > 2.5$ (or `spread_bp` is non-finite).

Priority-ordered strictly causal classification per coin `i` at bar `t`:
1. **Invalid / Warmup / Delisted** (`close <= 0` or `oi <= 0` or non-finite inputs) $\implies$ `NEUTRAL`, raw signal `0.0`, active hold cleared.
2. **`TOXIC_CONTINUATION` (Hard Toxicity Veto):** Triggers if:
   - When flat (`active_dir == 0`): `(|z_px| >= z_px_thresh)` AND (`oi_change > 0` OR `z_oi_drop <= -z_toxic_rise`), OR `(|z_px| >= 1.5 * z_px_thresh)` AND (`z_oi_drop < 0.5 * z_oi_drop_thresh`).
   - When in an active long rebound (`active_dir == +1`): adverse downward shock (`z_px <= -z_px_thresh` with rising OI, `z_px <= -1.5 * z_px_thresh` with unflushed OI, or `z_px <= -1.0` with `oi_change > 0`). Favorable upward reversion is NOT penalized as toxic.
   - When in an active short squeeze fade (`active_dir == -1`): symmetric adverse upward shock (`z_px >= +z_px_thresh` with rising OI, `z_px >= +1.5 * z_px_thresh` with unflushed OI, or `z_px >= +1.0` with `oi_change > 0`).
   - Action: Clear active hold, mark `toxicity_veto = True`, force **raw signal = `0.0`**.
3. **`LONG_FLUSH_REBOUND`:** Triggers when `z_px <= -z_px_thresh`, `z_oi_drop >= z_oi_drop_thresh`, `oi_change < 0`, `z_vol >= z_vol_thresh`, and pre-flush long crowding holds (`pre_oi_buildup_z >= z_crowd_oi` and (`pre_funding_pos_z >= z_crowd_fund` or `pre_funding_pos_raw >= f_min`), or extreme flush `z_oi_drop >= 1.5 * z_oi_drop_thresh` with `pre_oi_buildup_z >= 0.5 * z_crowd_oi` and `pre_funding_pos_raw > 0`).
   - Latches `active_dir = +1`, `conviction = clip(I_long_flush / 4.0, 0.25, 1.0)` with causal linear decay `1 - age / H` over `age = 0..H-1`.
   - If spread is blown out (`spread_veto = True`), weight stays `0.0` while the latch persists so entry executes once spread normalizes inside `H` hours (provided no toxicity veto fires).
4. **`SHORT_SQUEEZE_FADE`:** Exact mirror image (`z_px >= +z_px_thresh`, `z_oi_drop >= z_oi_drop_thresh`, `oi_change < 0`, `z_vol >= z_vol_thresh`, pre-flush short crowding). Latches `active_dir = -1`.
5. **`CROWDED_LONG` / `CROWDED_SHORT`:** When no flush/toxic state is active and `z_oi_build >= z_crowd_oi` with `z_fund >= z_crowd_fund`, `f >= f_min` (`CROWDED_LONG`, short carry lean `-lambda_crowd * conv`) or `z_fund <= -z_crowd_fund`, `f <= -f_min` (`CROWDED_SHORT`, long carry lean `+lambda_crowd * conv`). Contrarian lean is blocked to `0.0` if spread is blown out or if rising OI accompanies a `>= 1.5σ` move against the lean.
6. **`NEUTRAL`:** Raw signal `0.0`.

### 2.4 Volatility-Scaled Bounded Target Weights (Mainnet Pilot Parity)
At each bar `t`:
$$\sigma^{\text{ann}}_{i,t} = \max(\sigma^{\text{size}}_{i,t},\; 10^{-4}) \cdot \sqrt{8760}$$
$$\tilde{w}_{i,t} = \text{raw\_signal}_{i,t} \cdot \frac{\sigma_{\text{coin\_target}}}{\sigma^{\text{ann}}_{i,t}}, \qquad \sigma_{\text{coin\_target}} = 0.025$$
$$w^{(1)}_{i,t} = \text{clip}\!\left(\tilde{w}_{i,t},\; -\text{max\_coin},\; +\text{max\_coin}\right), \qquad \text{max\_coin} = 0.05$$
$$w_{i,t} = \begin{cases} w^{(1)}_{i,t} \cdot \dfrac{\text{max\_gross}}{\sum_j |w^{(1)}_{j,t}|} & \text{if } \sum_j |w^{(1)}_{j,t}| > \text{max\_gross} \\ w^{(1)}_{i,t} & \text{otherwise} \end{cases}, \qquad \text{max\_gross} = 2.0$$
Any coin with missing/non-positive `close[t, i]` is forced to `0.0` causally.

---

## 3. Realistic Execution & Stress Cost Model (`backtest_liquidation_cascade`)

Every fill is priced conservatively (zero mid-price fills), adhering to `docs/GROUND_TRUTH.md` §1.1 & §6.2:
1. **Execution timing & delay stress:**
   - Target weight $w^{\text{sig}}_t$ decided at bar `t` close is executed at bar `t + d` close ($w^{\text{exec}}_t = w^{\text{sig}}_{t-d}$), where $d = 0$ is base closed-bar execution and $d = 1$ is the **1-bar execution delay stress mode**.
   - Position held across hour `t` (`[t, t + 1h)`) is $h_t = w^{\text{exec}}_{t-1}$, earning price return $r^{\text{simple}}_{i,t} = P_{i,t}/P_{i,t-1} - 1$.
2. **Hourly funding settlement:**
   - $\text{funding\_pnl}_{i,t} = -h_{i,t} \cdot f_{i,t}$ (long pays positive rate; entry bar settlement is never charged, only settlements strictly after entry up to exit).
3. **Venue fee:**
   - Base default: **4.5 bp** Hyperliquid perp taker fee per side (`PERP_TAKER_BP = 4.5`; maker `1.5 bp` is documented for reference only and NOT assumed for urgent cascade execution).
4. **Dynamic cascade-widened slippage & 3x cascade spread stress:**
   - Strictly causal shock multiplier at execution bar `t`:
     $$m^{\text{shock}}_{i,t} = \text{clip}\!\left(0.5 \cdot \max(|z^{\text{px}}_{i,t}| - 1.0,\; 0) + 0.5 \cdot \max(z^{\text{oi\_drop}}_{i,t} - 1.0,\; 0),\; 0.0,\; 5.0\right)$$
   - At a typical 3-sigma cascade (`|z_px| = 3`, `z_oi_drop = 3`), $m^{\text{shock}} = 2.0 \implies (1 + m^{\text{shock}}) = \mathbf{3.0\times}$ widening!
   - One-way slippage: $\text{slip\_bp}_{i,t} = \text{base\_slip\_bp} \cdot (1 + m^{\text{shock}}_{i,t})$ (default `base_slip_bp = 4.0 bp`, or volume-tiered `2.0 / 6.0 bp`).
   - One-way half-spread: $0.5 \cdot s_{i,t}$ when observed `spread_bp` is supplied; otherwise $0.5 \cdot \text{base\_spread\_bp} \cdot (1 + m^{\text{shock}}_{i,t})$ (default `base_spread_bp = 2.0 bp`, widening to `6.0 bp` full / `3.0 bp` half-spread during 3x cascades).
   - Total trade cost on turnover $\tau_{i,t} = |w^{\text{exec}}_{i,t} - w^{\text{exec}}_{i,t-1}|$:
     $$\text{trade\_cost}_{i,t} = \tau_{i,t} \cdot \left(\text{fee\_bp} + \text{slip\_bp}_{i,t} + \text{half\_spread\_bp}_{i,t}\right) \cdot \text{cost\_mult} \cdot 10^{-4}$$
5. **Causal delisting exit penalty:** If $|h_{i,t}| > 0$ and $P_{i,t}$ becomes missing or $\le 0$, charge `100 bp * cost_mult` on $|h_{i,t}|$.
6. **Stress modes:**
   - **2x-cost stress:** `cost_mult = 2.0` (doubles fees, dynamic slippage, spread, and delist penalty).
   - **1-bar delay stress:** `delay_bars = 1` (shifts execution 1 hour later).

---

## 4. Splits, Validation Controls, `PORTFOLIO_GATES` & Kill Criteria

### 4.1 Data Split & Single-Use Holdout Discipline (`docs/GROUND_TRUTH.md` §5)
- **Prerequisite dataset:** Hourly closed-bar OHLCV + base-unit contract OI + hourly funding (Hyperliquid tape `ctx` + `bbo` + 1h bars, or Binance hourly perp archive with contract OI & reconstructed/actual funding).
- **Split (fixed prior to inspecting real data):**
  - Development: first 65% of available full-history multi-coin hourly OI/funding record (evaluated with purged K-fold CV with 24h embargo + CSCV Probability of Backtest Overfitting `PBO < 0.30`).
  - Holdout: final 35% of available record — **strictly sealed behind `HoldoutGuard`** (`reports/liquidation_cascade_holdout_opened.txt`), opened at most ONCE and ONLY after every development gate passes.

### 4.2 Mandatory Statistical & Causality Controls
1. **Bit-for-bit Lookahead Perturbation Invariance:** Mutating all bars strictly after any cutoff `t_cut` must leave `compute_crowding_state`, `cascade_signals`, and `backtest_liquidation_cascade` outputs at `<= t_cut` bit-for-bit identical (`check_exact=True`).
2. **Shuffled-Label Null Control (200 deterministic draws):** Shuffling forward return/funding labels (and rebuilding price paths from shuffled returns) must yield mean net Sharpe `<= 0.0`, and real development Sharpe must exceed the shuffled null by `>= +2.0` control standard deviations.
3. **Cross-Sectional Permutation Control:** Permuting coin labels of target weights while preserving gross/turnover/costs must yield mean Sharpe `<= 0.0`.
4. **Ablation Control:** Must beat naive price+volume cascade fading (without OI drop confirmation and without the toxicity veto) on both net Sharpe and max drawdown.

### 4.3 `PORTFOLIO_GATES` & Promotion Bar (`apex/portfolio.py:26` & `docs/GROUND_TRUTH.md` §5)
**ALL** of the following gates are required to advance from development to holdout, and to survive holdout into forward paper shadow:
- **Standard APEX `PORTFOLIO_GATES`:**
  - `profit_factor > 1.2`
  - `PSR > 0.95`
  - `DSR > 0.90` (deflated against firm-wide `REGISTRY_TRIALS` and `FIRM_SR_SD = 0.91`)
  - Block-bootstrap 95th-percentile max drawdown `mc_mdd_p95 < 0.25` (25%)
  - `trades >= 100` discrete liquidation/crowding trades
- **APEX Development & Stress Gates:**
  - Net development Sharpe `>= 0.75` (daily-resampled, annualized `sqrt(365)`)
  - Net Sharpe `> 0.0` under **2x-cost stress** (`cost_mult = 2.0`)
  - Net Sharpe `> 0.0` under **1-bar execution delay stress** (`delay_bars = 1`)
  - CSCV PBO `< 0.30`; max realized drawdown `< 15%`
- **Single-Use Holdout Survival Bar:**
  - Net holdout Sharpe `>= 0.50`, `profit_factor > 1.2`, max drawdown `< 15%`, positive net PnL at `cost_mult = 2.0`.
- **Promotion scope:** Passing all gates earns a **forward paper shadow run ONLY** (`OFF` on mainnet). Real capital requires separate explicit owner authorization per `AGENTS.md`.

### 4.4 Explicit Kill Criteria
- **Research Kill (retire immediately, do NOT re-tune on holdout):**
  1. Fails any development `PORTFOLIO_GATES` criterion, OR negative net Sharpe at `cost_mult = 2.0` or `delay_bars = 1`.
  2. Fails to beat naive no-OI / no-veto cascade fading baseline (disproving the OI reflexivity mechanism).
  3. Fails single-use holdout (`holdout_sharpe < 0.50` or negative net return after realistic cascade costs).
- **Forward Paper / Shadow Kill (halt sleeve immediately):**
  1. Rolling 30-day realized slippage exceeds modelled `base_slip_bp * (1 + shock_mult)` by `> 2.0x`.
  2. Strategy hits `>= 10%` drawdown from peak or `>= 3%` single-day loss (matching mainnet pilot `hl_core_exec` hard stops in `docs/GROUND_TRUTH.md` §4).
  3. Any observed failure of the toxicity veto (positive long fill executed on a coin whose OI expanded during a crash bar) or any breach of `max_coin = 0.05` / `max_gross = 2.0`.
  4. Shadow paper Sharpe `< 0.0` after 90 calendar days and `>= 100` scored trades.

---

*One cluster, one trial upon main-agent registration in `docs/HL_EDGE.md`.*
