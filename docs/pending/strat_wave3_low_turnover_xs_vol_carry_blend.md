# Alpha Wave 3 Math Spec — Section 151 / Cluster 320: `low_turnover_xs_vol_carry_blend`

**Status:** Pre-registered in `docs/HL_EDGE.md` Section 151 (Cluster 320; trial count raised to 320) BEFORE any execution on real `data/universe/`.

## 1. Problem & Economic Mechanism

Wave 1 (`HL_EDGE 144`, `core_netted_combo`) showed that netting carry against an orthogonal price sleeve cut turnover `25.46%` and lifted dev Sharpe to `0.7908` (`+10.23%/yr`, 2× cost SR `0.5325`, 1d-late SR `0.5849`), missing the `< 15%` drawdown bar by just `1.07 pp` (`16.07%`) and carrying too much turnover (`~35–45x/yr`) from fast 7d carry and 28d momentum with no portfolio-level volatility target or drawdown control.

`low_turnover_xs_vol_carry_blend` fixes all three structural bottlenecks simultaneously with zero curve-fitting:
1. **Slow Deadband-Filtered Live-Observable Carry (Sleeve A):** 14-day smoothed `shift(1)` Binance funding + 14-day rolling tranche glide cuts carry rank churn in half while preserving persistent structural carry.
2. **Slow Volatility-Managed Trend & Breakout (Sleeve B):** 60d/120d time-series volatility-managed trend + 60d Donchian channel position (50%) blended with 60d/120d cross-sectional vol-scaled momentum (50%), smoothed over a 14-day glide. Combines bear/bull crash convexity (`hl_trend100` C142 mechanism) with cross-sectional netting against carry (when crowded coins rally with high positive funding, carry shorts and trend longs cancel before touching the exchange).
3. **Strictly Causal `t - 1` Portfolio Volatility Targeting + Vol-Spike & Drawdown De-Risking Overlay (Component C):** causal risk-parity sleeve allocation (`shift(1)`), `8%/yr` portfolio volatility targeting (`t - 1`), market vol-spike damping (`10d / 180d > 1.5`), and an iterative causal `t - 1` drawdown throttle (`5% -> 12%` DD), finalized through mainnet pilot caps (`5%` per coin, `2.0x` gross) and a `0.40%` netted no-trade band to hold total turnover strictly `< 20x/yr`.

## 2. Exact Mathematical Specification

### Clock, Universe & Cost Model
- Universe: `data/universe/*.parquet` (900 Binance perps including delisted coins). Eligible set $\mathcal{E}_t$: trailing 30-day median USD volume `>= $500,000`, top `50` coins (`large = top 10` for `2.0 bp` slip, ranks 11–50 pay `6.0 bp` slip, all pay `4.5 bp` HL perp taker fee + actual daily funding + `100 bp` causal delist penalty).
- Decisions made at UTC close `t` using ONLY data `<= t`; held over day `t + 1` (`held = w.shift(1)`).

### Sleeve A — Slow Live-Observable Carry (`w_A`)
- Signal: 14-day rolling mean (`min_periods = 7`) of live-observable lagged funding $F^{\text{obs}}_{i,t} = F_{i,t-1-L}$ ($L = \text{signal\_lag}$).
- Cross-section on $\mathcal{E}_t$: short top third, long bottom third, inverse 30-day log-return volatility weighted (`0.5` gross per leg, `1.0x` base gross), clipped at `max_coin = 0.05`, dollar-neutralized (`pos_sum == neg_sum`, `|net_alts| <= 0.25`).
- Low-turnover glide: 14-day causal rolling mean `w_A_raw.rolling(14, min_periods=1).mean()`, masked to `P > 0`.

### Sleeve B — Slow Volatility-Managed Trend & Breakout (`w_B`)
Using log prices $p_{i,t} = \ln(P_{i,t})$ and trailing 30-day log-return volatility $\sigma_{i,t}$ (`clip >= 0.005`), shifted by `signal_lag`:
1. Multi-horizon vol-scaled return scores:
   $$z^{(60)}_{i,t} = \text{clip}\!\left(\frac{p_{i,t} - p_{i,t-60}}{\sigma_{i,t}\sqrt{60}},\; -2,\; 2\right), \quad z^{(120)}_{i,t} = \text{clip}\!\left(\frac{p_{i,t} - p_{i,t-120}}{\sigma_{i,t}\sqrt{120}},\; -2,\; 2\right)$$
   (falling back to $z^{(60)}$ when `60 <= age < 120`), combined $z^{\text{slow}}_{i,t} = 0.5(z^{(60)}_{i,t} + z^{(120)}_{i,t})$.
2. 60-day Donchian channel position:
   $$b^{(60)}_{i,t} = 2\cdot\frac{P_{i,t} - \min_{k\in[0,59]} P_{i,t-k}}{\max_{k\in[0,59]} P_{i,t-k} - \min_{k\in[0,59]} P_{i,t-k} + 10^{-12}} - 1 \in [-1, +1].$$
3. **Time-Series Vol-Managed Leg (50% budget, max gross `0.5x`):**
   $$s^{\text{ts}}_{i,t} = 0.5\tanh\!\left(z^{\text{slow}}_{i,t}\right) + 0.5 b^{(60)}_{i,t} \in [-1, 1], \qquad w^{\text{ts}}_{i,t} = \text{clip}\!\left(0.5 \cdot \frac{s^{\text{ts}}_{i,t} / \sigma_{i,t}}{\sum_{j\in\mathcal{E}_t} (1/\sigma_{j,t})},\; -0.05,\; 0.05\right).$$
   (Denominator uses full-universe risk budget so choppy regimes with small $|s^{\text{ts}}|$ naturally de-lever toward cash!)
4. **Cross-Sectional Slow Momentum Leg (50% budget, `0.5x` gross dollar-neutral):**
   Long top third / short bottom third of $z^{\text{slow}}_{i,t}$ on $\mathcal{E}_t$, inverse-vol weighted to `0.25` per leg, clipped `0.05`, dollar-neutralized.
5. **Combined Sleeve B:** $w^{\text{B,raw}}_{i,t} = \text{clip}(w^{\text{ts}}_{i,t} + w^{\text{xs}}_{i,t}, -0.05, 0.05)$, smoothed by 14-day causal rolling mean glide, masked to `P > 0`.

### Component C — Causal `t - 1` Netting, Vol-Targeting & Risk Overlay
1. **Risk-Parity Sleeve Allocation (strictly `t - 1`):** from standalone causal daily net returns $r^{(A)}, r^{(B)}$, compute trailing 60-day realized volatilities strictly through $t - 1$ (`shift(1)`). Inverse-vol shares $\alpha^{(A)}_t, \alpha^{(B)}_t \in [0.25, 0.75]$ (`sum = 1`), smoothed with 7d causal EMA.
2. **Pre-Execution Cross-Sleeve Netting:**
   $$w^{\text{net}}_{i,t} = \alpha^{(A)}_t w^{(A)}_{i,t} + \alpha^{(B)}_t w^{(B)}_{i,t}.$$
3. **Causal `t - 1` Portfolio Vol Target (`target_vol_ann = 0.08`):**
   From unscaled netted daily net returns $r^{\text{net}}$ strictly through $t - 1$:
   $$m^{\text{vol}}_t = \text{clip}\!\left(\frac{0.08}{\max(0.04,\; \hat{\sigma}_{30}(r^{\text{net}})_{t-1}\sqrt{365})},\; 0.25,\; 1.50\right).$$
4. **Causal `t - 1` Market Vol-Spike De-Risking:**
   Equal-weighted eligible market daily log-return vol $\hat{\sigma}^{\text{mkt}}_{10,t-1}$ vs $\hat{\sigma}^{\text{mkt}}_{180,t-1}$:
   $$m^{\text{spike}}_t = \text{clip}\!\left(\frac{1.5}{\max(1.5,\; \hat{\sigma}^{\text{mkt}}_{10,t-1} / \hat{\sigma}^{\text{mkt}}_{180,t-1})},\; 0.35,\; 1.0\right).$$
5. **Iterative Causal `t - 1` Drawdown Throttle & Final Netted Band (Single Forward Pass):**
   Maintaining realized overlay-scaled equity $E_{t-1}$ and running peak $H_{t-1}$ strictly through $t - 1$ (realized from $w^{\text{final}}_{t-2}$ on bar $t - 1$, zero future dependence!):
   $$DD_{t-1} = 1 - E_{t-1}/H_{t-1}, \qquad m^{\text{dd}}_t = \text{clip}\!\left(1.0 - 0.75\cdot\frac{\max(0,\; DD_{t-1} - 0.05)}{0.12 - 0.05},\; 0.25,\; 1.0\right).$$
   Combined scalar $m^{\text{raw}}_t = \text{clip}(m^{\text{vol}}_t \cdot m^{\text{spike}}_t \cdot m^{\text{dd}}_t, 0.20, 1.50)$, passed through causal deadband `0.10`, multiplied into $w^{\text{net}}_t$, clipped to `max_coin = 0.05` and `max_gross = 2.0`, and passed through the causal `final_no_trade_band = 0.004` (`0.40%` per coin; exits to `0` and cap breaches always execute).

## 3. Split, Controls & Pre-Registered Dev Bar

- **Split:**
  - Development: `2022-03-01..2024-12-31` (1,037 days, 2.84 years).
  - Holdout: `2025-01-01..2026-09-30` (638 days) — **STRICTLY SEALED** behind `HoldoutGuard` (`reports/low_turnover_xs_vol_carry_blend_holdout_opened.txt`), opened NEVER unless every single dev bar passes.
- **Controls (50 deterministic draws each):**
  1. **Primary matched control (circular time-shift + cross-sectional permutation):** shifts the realized weight matrix circularly by random $k \in [30, T-30]$ and permutes coin columns (exact same gross, turnover, and costs; breaks both timing and selection).
  2. **Secondary control (pure cross-sectional permutation):** permutes coin columns on identical dates.
- **Development Pass Bar (ALL required):**
  1. Net Sharpe `>= 0.80` and Newey-West lag-7 `t >= 2.0`.
  2. Max drawdown `<= 15.0%`.
  3. Annualized turnover `< 20.0x/yr`.
  4. Double-cost Sharpe `> 0.40`.
  5. 1-day-late Sharpe `> 0.40`.
  6. Beats primary matched permutation control by `>= +2.0 sd`.
  7. Positive cross-sleeve netting turnover reduction (`turnover_reduction_pct > 0.0`).
  8. Deflated Sharpe Ratio reported at `REGISTRY_TRIALS = 320` (`FIRM_SR_SD = 0.91`), alongside 4-regime hostile stress destruction and purged/embargoed walk-forward stability.
- **One cluster, one trial (Cluster 320).**
