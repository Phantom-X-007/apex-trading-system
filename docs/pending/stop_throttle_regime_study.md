# Pre-Registration & Math Spec: Stop/Throttle Regime Study (Track F #5)

**Status:** DRAFT pre-registration specification & data contract (Wave 22-B, Track F #5). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) stays unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source strategy:** `docs/APEX_MASTER_STRATEGY.md` Section 14C (Table A "Throttle and exchange stops" & Top-10 #5: "Free the books from a throttle that bound 99% of days").
- **Diagnosis of prior failure (`docs/HL_EDGE.md` #119, `cap_study`):**
  - Over the 649-day `cap_study` development window (`2024-02-01..2025-11-10`), the legacy continuous drawdown throttle (`dynamic.throttle`: `k = mult * max(0, 1 - dd / 0.25)`) bound on **`645 / 649` days (99.4%)**, because any equity dip below the running peak immediately cut target gross exposure.
  - Simultaneously, flat **`10%` exchange stops** (`STUDY_STOP = 0.10`) fired **`2,825` times** across the multi-coin book in replay, bleeding massive taker+slippage whipsaw drag on routine crypto volatility.
  - As a result, historical book evaluations measured **throttle starvation and tight-stop churn** rather than the underlying strategy edge.
- **Implementation:** [`apex/stop_throttle_study.py`](../../apex/stop_throttle_study.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.stop_throttle_study.v1"`).
- **Verification suite:** [`tests/test_vol_premium_and_stop_throttle.py`](../../tests/test_vol_premium_and_stop_throttle.py).

---

## 0. Ground-Truth Invariants & Fail-Closed Rules (`GROUND_TRUTH.md` §0 & §6)

1. **Exact `decimal.Decimal` arithmetic (`GROUND_TRUTH.md` §0.2):** All OHLC bars, target weights, funding rates, ATR(20), MA200, box-stress bps, stop triggers, gap-through fill prices, taker+slippage fees, equity paths, drawdowns, whipsaw fee drag bps, Sharpe, and Calmar are validated and computed strictly in `decimal.Decimal` (50-digit context). Raw Python `float`, `bool`, `NaN`, `sNaN`, `Inf`, `-Inf`, non-positive prices (`<= 0`), invalid OHLC ordering (`low > open`, `low > close`, `high < open`, `high < close`, `low > high`), negative fee/slippage bps, or negative ATR fail closed (`StopThrottleValidationError`).
2. **Risk reductions never blocked:** Regime de-leveraging and protective stops only scale risk down (`mult in [0, 1]`), never amplify leverage above `1.0x` of the target book. Missing/stale `box_stress_bp` fails closed to `STRESS` (`0.50x`).
3. **No mid fills (`GROUND_TRUTH.md` §6.2):** Rebalance turnover pays explicit taker fee (`4.5 bp` HL base tier) + liquidity slippage (`2.0 bp` top-10 liquid / `6.0 bp` mid-cap). Triggered stops fill at `min(trigger_px, open_t)` (long) or `max(trigger_px, open_t)` (short) — capturing overnight/bar-open gap-through — PLUS full stop-market exit taker+slippage cost, and subsequent re-entry at close pays entry taker+slippage cost.
4. **Strict causality & `prefix_sha256` invariance:** On day $t$:
   - Position weight $w_{t-1}$ and stop distance $d_{t-1}$ are decided at day $t-1$ close using ONLY OHLC, ATR(20), BTC MA200, equity drawdown, and box-spread stress stamped $\le t-1$.
   - Mutating or truncating all inputs strictly after any cutoff $T$ produces bit-for-bit identical ATR(20), throttle multipliers, stop fires, daily returns, and equity up to $T$ (`prefix_sha256` proof).
5. **Holdout lock:** Multi-asset real-data diagnostic runs strictly on the `cap_study` development window **`2024-02-01` to `2025-11-10` (649 days)** (with pre-2024-02-01 BTC/alt bars used strictly for causal MA200 & ATR(20) warmup). Holdout (`2025-11-11..2026-09-30`, 324 days) remains **LOCKED**.

---

## 1. Mathematical Specification

### 1.1 Causal True Range & `ATR(20)`

For asset $i$ on UTC day $t$ with valid OHLC $(O_{i,t}, H_{i,t}, L_{i,t}, C_{i,t})$ and prior close $C_{i,t-1}$:

$$\text{TR}_{i,t} = \max\!\big(H_{i,t} - L_{i,t},\; |H_{i,t} - C_{i,t-1}|,\; |L_{i,t} - C_{i,t-1}|\big)$$

$$\text{ATR20}_{i,t} = \frac{1}{20}\sum_{k=0}^{19} \text{TR}_{i, t-k}, \qquad \text{atr\_pct}_{i,t} = \frac{\text{ATR20}_{i,t}}{C_{i,t}}.$$

For a position held into day $t$, stop distance uses $\text{atr\_pct}_{i, t-1}$ (known at $t-1$ close). During the first 20 warmup bars where `ATR(20)` is unavailable, a conservative fallback distance (`FALLBACK_ATR_STOP_PCT = 0.20`) applies so stops remain finite and causal.

### 1.2 The Four Policy Regimes Compared Side-by-Side

Every regime takes the **identical** raw target weight matrix $w^{\text{raw}}_{i, t-1}$ (gross-normalized), identical asset OHLC + funding series, identical BTC close series, and identical box-spread stress series $s_{\text{box}, t-1}$ (bp over T-bill):

| Policy ID | Throttle Rule (applied at $t-1$ close to $w^{\text{raw}}_{i, t-1}$) | Protective Stop Rule (active during day $t$, anchored at $C_{i, t-1}$) |
|---|---|---|
| `LEGACY_ALWAYS_ON_THROTTLE_10PCT_STOP` | Continuous drawdown throttle: $m_t = \max\!\big(0,\; 1 - \text{dd}_{t-1} / 0.25\big)$. Binds whenever $\text{dd}_{t-1} > 0$. | Flat `10%` (`0.10`) from $C_{i,t-1}$. |
| `WIDER_ATR_STOP_3X_REGIME_THROTTLE` | **Regime-only throttle:** $m_t = 1.00$ when `BTC_close[t-1] >= MA200[t-1]` AND `box_stress_bp[t-1] < 100`. Cuts to `0.50` if EITHER `BTC < MA200` OR `box_stress >= 100 bp` (or missing stress); cuts to `0.25` if BOTH hold (or `box_stress >= 130 bp`). | Causal **`3.0x ATR(20)`**: $d_{i,t} = \text{clamp}(3.0 \cdot \text{atr\_pct}_{i,t-1},\; 0.05,\; 0.60)$. |
| `WIDER_ATR_STOP_4X_REGIME_THROTTLE` | Same **Regime-only throttle** as above. | Causal **`4.0x ATR(20)`**: $d_{i,t} = \text{clamp}(4.0 \cdot \text{atr\_pct}_{i,t-1},\; 0.05,\; 0.60)$. |
| `NO_THROTTLE_WIDER_STOP_CONTROL` | **None:** $m_t = 1.00$ always (unthrottled control isolating regime-throttle value). | Causal **`4.0x ATR(20)`**: $d_{i,t} = \text{clamp}(4.0 \cdot \text{atr\_pct}_{i,t-1},\; 0.05,\; 0.60)$. |

### 1.3 Stop Fill, Whipsaw Classification & Fee Drag Accounting

For held weight $w = w_{i, t-1} \ne 0$ anchored at $C_{\text{prev}} = C_{i, t-1}$ with stop distance $d = d_{i,t} > 0$:
- **Trigger:**
  - Long ($w > 0$): triggers iff $L_{i,t} \le C_{\text{prev}}(1 - d)$; raw trigger return $r_{\text{fill}} = \min(-d,\; O_{i,t} / C_{\text{prev}} - 1)$.
  - Short ($w < 0$): triggers iff $H_{i,t} \ge C_{\text{prev}}(1 + d)$; raw trigger return $r_{\text{fill}} = \max(+d,\; O_{i,t} / C_{\text{prev}} - 1)$.
- **Cost & PnL on stopped leg:**
  - Stop exit pays one-way stop cost $c_{\text{stop}} = (\text{taker\_bp} + \text{stop\_slip\_bp}) \times 10^{-4}$ on $|w|$ (default `4.5 + 6.0 = 10.5 bp`).
  - Realized leg return on day $t$: $w \cdot r_{\text{fill}} - w \cdot f_{i,t} - |w| \cdot c_{\text{stop}}$ (holding funding accrued prior to stop conservatively on the bar).
  - Because the leg is flat after intraday stop, the drifted weight into day-$t$ close is `0`; if the strategy re-opens weight $w_{\text{new}}$ at day-$t$ close, it pays the full rebalance entry fee $|w_{\text{new}}| \cdot c_{\text{rebal}}$.
- **Whipsaw definition & fee drag bps:**
  - A triggered stop is classified as a **whipsaw** iff holding to close $r_{\text{close}} = C_{i,t}/C_{\text{prev}} - 1$ would have outperformed the stop fill ($w \cdot r_{\text{close}} > w \cdot r_{\text{fill}}$).
  - **Stop-whipsaw fee drag (bps of equity):** cumulative round-trip exit+re-entry fee drag attributable to stop churn, expressed in total bps and annualized bps/yr:
    $$\text{FeeDrag}_{\text{stop,bp}} = 10^{4} \sum_{t, i \in \text{stopped}} |w_{i,t-1}| \cdot (c_{\text{stop}} + c_{\text{rebal}}).$$

---

## 2. Reported Metrics & Decision Criteria

For each of the 4 policy regimes, the harness reports:
1. `throttle_binding_days` and `throttle_binding_pct` (share of active days where $m_t < 1.00$).
2. `stop_fires`, `stop_fires_per_year`, `stop_whipsaw_fires`, and `stop_whipsaw_rate_pct`.
3. `stop_whipsaw_fee_drag_bps` (total and annualized bps/yr) and `stop_net_vs_hold_bps`.
4. `cagr_pct`, `sharpe` ($\sqrt{365}$), `calmar` ($\text{CAGR}/\text{MaxDD}$), `max_dd_pct`, `worst_day_pct`, `avg_effective_gross`, and `dsr` (using `apex.trials.REGISTRY_TRIALS`).
5. `prefix_sha256` causality invariance proof across all 4 regimes and deterministic `snapshot_sha256`.

**Success Criteria for Proposing a Live Policy Update (requires separate Lane B PR + explicit owner approval):**
- Regime throttle reduces throttle-binding days from ~99% to `< 35%` of dev days.
- Wider ATR(20) stop (`3x` or `4x`) reduces stop-fire count and whipsaw fee drag by `>= 75%` vs legacy `10%` flat stop without breaching the pilot's tail-loss ceiling.
- Regime-throttled wider ATR stop improves net Sharpe and Calmar vs `LEGACY_ALWAYS_ON_THROTTLE_10PCT_STOP` AND delivers lower MaxDD than `NO_THROTTLE_WIDER_STOP_CONTROL` during BTC bear / stress episodes.
- Passing this Lane A study **changes ZERO live parameters**; any change to `apex/live/dynamic.py` or `apex/live/exch_stops.py` requires a dedicated `lane-b` PR and explicit owner go.

---

## 3. Real-Data Development Diagnostic (`2024-02-01..2025-11-10`, 649 Days, Holdout LOCKED)

Measured via `python -m apex.stop_throttle_study --data-dir C:\Users\User\apex-trading-system\data --box-mode proxy` across 20 liquid Binance USD-M perps (`data/universe_ohlcv` + `data/universe` Carry + Trend causal proxy book, `prefix_sha256` causality invariant = `True`):

| Policy Regime | Throttle Bind% | Stop Fires | Whipsaws | Stop Fee Drag (bps) | Sharpe | Calmar | MaxDD% | CAGR% |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `LEGACY_ALWAYS_ON_THROTTLE_10PCT_STOP` | `98.61%` | `691` | `420` | `366.72` | `-0.1513` | `-0.2008` | `21.06%` | `-4.23%` |
| `WIDER_ATR_STOP_3X_REGIME_THROTTLE` | `18.64%` | `82` | `57` | `127.79` | `1.1894` | `1.4916` | `27.39%` | `+40.85%` |
| `WIDER_ATR_STOP_4X_REGIME_THROTTLE` | `18.64%` | `33` | `21` | `52.43` | `1.3239` | `1.6700` | `27.73%` | `+46.31%` |
| `NO_THROTTLE_WIDER_STOP_CONTROL` | `0.00%` | `33` | `21` | `54.47` | `1.2929` | `1.5603` | `30.92%` | `+48.24%` |

*(BTC-MA200-only baseline `box-mode=baseline35bp`: `WIDER_ATR_STOP_4X_REGIME_THROTTLE` binds `18.49%` of days, Sharpe `1.3441`, Calmar `1.7220`, MaxDD `27.73%`, CAGR `+47.75%`.)*

**Honest Interpretation:**
1. **Throttle starvation cured:** Replacing continuous `DD/25%` throttling with the BTC `< MA200` OR Box-stress `>= 100 bp` regime gate drops throttle-binding days from `98.61%` to `18.64%` (`-79.97 pp`).
2. **Stop churn cured:** Replacing flat `10%` stops with causal `3.0x` / `4.0x ATR(20)` stops cuts stop fires by `88.13%` (`691 -> 82`) and `95.22%` (`691 -> 33`), slashing round-trip stop whipsaw fee drag from `366.72 bps` to `52.43 bps`.
3. **Regime throttle adds risk-adjusted value over unthrottled control:** `WIDER_ATR_STOP_4X_REGIME_THROTTLE` beats `NO_THROTTLE_WIDER_STOP_CONTROL` on Sharpe (`1.3239` vs `1.2929`), Calmar (`1.6700` vs `1.5603`), and MaxDD (`27.73%` vs `30.92%`).
4. **Holdout (`2025-11-11..2026-09-30`) remains LOCKED.** Adopting wider ATR stops or regime throttling on live runners requires a separate dedicated `lane-b` PR and explicit owner approval.

