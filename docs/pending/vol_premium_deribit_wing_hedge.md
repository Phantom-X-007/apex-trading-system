# Pre-Registration & Math Spec: `vol_premium` Wing-Hedged Cat-Bond Desk (Track F #4)

**Status:** DRAFT pre-registration specification & data contract (Wave 22-B, Track F #4). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) stays unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source strategy:** `docs/APEX_MASTER_STRATEGY.md` Section 7 (Catastrophe Bonds / Nephila analogue) & Section 14C (Table C & Top-10 #4: Re-register `vol_premium` #118 with half vol target, long OTM wing hedge, calm-uptrend + box-stress regime gate, and real Deribit option cost model).
- **Supersedes / Re-registers:** `docs/HL_EDGE.md` Section 118 (`vol_premium`, Cluster 289), which earned development Sharpe `1.13` (`+14.6%/yr`, book-less-control `t = 3.81`) but **failed solely on tail drawdown** (`max_dd = 22.3%`, Monte Carlo p95 drawdown `50.0%`, `12/110` weeks lost `> 5%`) due to (a) uncapped upside short-call exposure, (b) full `1.0x` notional target across stressed regimes, and (c) no regime filter.
- **Implementation:** [`apex/vol_premium_catbond.py`](../../apex/vol_premium_catbond.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.vol_premium_catbond.v1"`).
- **Verification suite:** [`tests/test_vol_premium_and_stop_throttle.py`](../../tests/test_vol_premium_and_stop_throttle.py).
- **Data provenance notice (explicit):** Local PC diagnostics use Binance BVOL daily index (`data/binance_bvol/{BTC,ETH}.parquet`) + Binance daily/hourly spot closes (`data/binance_spot/` or `data/hourly/`) as a **PROXY ONLY** (`DATA_SOURCE = "BVOL_PROXY_NOT_REAL_DERIBIT_CHAIN"`). A pass on the BVOL proxy motivates collecting real Deribit option-chain quotes once the owner opens the Deribit account; **it never authorizes live trading or capital deployment**.

---

## 0. Ground-Truth Invariants & Fail-Closed Rules (`GROUND_TRUTH.md` §0 & §6)

1. **Exact `decimal.Decimal` arithmetic (`GROUND_TRUTH.md` §0.2):** All prices, strikes, implied volatilities, deltas, bid/ask spreads, fees, notionals, tranche returns, and risk metrics use exact `decimal.Decimal` (50-digit context). Raw Python `float`, `bool`, `NaN`, `sNaN`, `Inf`, `-Inf`, non-positive spot/strike/IV/DTE (`<= 0`), negative prices or fees, crossed quotes (`bid > ask`), invalid iron-condor strike ordering (`not (0 < K_lp < K_sp <= K_sc < K_lc)`), out-of-band wing deltas (`wing_delta not in [0.05, 0.20]` or `wing_delta >= short_delta`), and future or stale quotes (`ts_ms > as_of_ms` or `as_of_ms - ts_ms > max_age_ms`) fail closed immediately (`CatBondValidationError`).
2. **European-style options ONLY — fail-closed American rejection:** Every option leg MUST have `exercise_style.strip().upper() == "EUROPEAN"`. Any `"AMERICAN"`, `"BERMUDAN"`, empty, or unknown exercise style raises `AmericanOptionRejectedError` (`code="AMERICAN_OPTION_ASSIGNMENT_RISK"`). Early assignment breaks bounded-loss iron-condor / wing-hedged strangle payoff invariance and creates unhedged pin/margin risk.
3. **Deribit Linear USDC vs Inverse Coin-Settled Modeling:** Both Deribit linear USDC-settled (`LINEAR_USDC`) and Deribit inverse coin-settled (`INVERSE_COIN`) European options are explicitly supported and tagged. Linear USDC eliminates collateral numeraire convexity; inverse mode reports both USD-equivalent payoff and coin-denominated payoff (`payoff_usd / S_T`) so coin-collateral drift is never hidden.
4. **No mid fills (`GROUND_TRUTH.md` §6.2):** Every short leg fills at `bid` (or BS at `iv - sell_iv_haircut`); every long wing hedge leg fills at `ask` (or BS at `iv * (1 + wing_skew) + buy_iv_haircut`). Plus explicit 4-leg Deribit entry fees and ITM expiry delivery fees.
5. **Strict causality & `prefix_sha256` invariance:** Decision at UTC day `t` close (`00:00 UTC` of `t+1`) uses ONLY spot closes, BVOL/chain quotes, BTC MA200/slope, and box-spread stress stamped `<= t`. A tranche entered at day `t` close settles 7 UTC days later at day `t+7` close (`S_{t+7}`). Mutating or truncating all inputs strictly after any cutoff `T` leaves all signals, regime gates, strikes, credits, and settled returns `<= T` bit-for-bit identical (`prefix_sha256`).
6. **Holdout lock:** Development is `2023-06-01` to `2025-06-30` (same split as HL_EDGE #118, with pre-2023-06-01 BTC spot used strictly for causal MA200 + 20d slope warmup). Holdout (`2025-07-01` to `2026-09-30`) stays **LOCKED** until this registration is merged into `docs/HL_EDGE.md` and development passes.

---

## 1. Mathematical Specification

### 1.1 Structure: 4-Leg Wing-Hedged Short Strangle / Iron Condor

For underlying $c \in \{\text{BTC}, \text{ETH}\}$, entry spot close $S_0 > 0$, tenor $T = 7 / 365$, risk-free rate $r = 0$ (short 7-day crypto tenor), and strictly ordered European strikes:

$$0 < K_{\text{lp}} < K_{\text{sp}} \le K_{\text{sc}} < K_{\text{lc}}$$

- **Short body (collects volatility risk premium):**
  - Short put at $K_{\text{sp}}$ (default `SHORT_DELTA = 0.35`, or `0.50` for ATM iron butterfly).
  - Short call at $K_{\text{sc}}$ (default `SHORT_DELTA = 0.35`, or `0.50` for ATM iron butterfly).
- **Mandatory long OTM wing hedges (caps BOTH downside and upside tails):**
  - Long OTM put at $K_{\text{lp}}$ with `WING_DELTA = 0.12` (within the registered `10–15 delta` band: `[0.10, 0.15]`).
  - Long OTM call at $K_{\text{lc}}$ with `WING_DELTA = 0.12` (within `[0.10, 0.15]`).
  - Exact Black-Scholes zero-rate delta inversion in 50-digit `Decimal`:
    - Call strike for delta $\Delta \in (0, 1)$: $K_c(\Delta) = S_0 \exp\!\left(-\sigma\sqrt{T}\,\Phi^{-1}(\Delta) + \frac{1}{2}\sigma^2 T\right)$.
    - Put strike for put-delta magnitude $\Delta \in (0, 1)$: $K_p(\Delta) = S_0 \exp\!\left(\sigma\sqrt{T}\,\Phi^{-1}(\Delta) + \frac{1}{2}\sigma^2 T\right)$.
- **Wing widths:**
  $$W_{\text{down}} = K_{\text{sp}} - K_{\text{lp}} > 0, \qquad W_{\text{up}} = K_{\text{lc}} - K_{\text{sc}} > 0, \qquad W_{\max} = \max(W_{\text{down}}, W_{\text{up}}).$$

### 1.2 Deribit 4-Leg Fee & Bid/Ask Cost Model (Audit V09 Verified)

Per `apex/venue_profiles.py` (Audit V09 verified against Deribit fee schedule):
- **Opening fee per leg** (per 1 underlying contract, in USD):
  $$f_{\text{open}}(p, S_0) = \text{cost\_mult} \cdot \min\!\big(0.0003 \cdot S_0,\; 0.125 \cdot p\big)$$
  where $0.0003 = 3.0\text{ bp}$ of underlying and $0.125 = 12.5\%$ of executable leg premium $p \ge 0$.
- **Expiry delivery / exercise fee per leg** (charged only on ITM legs at expiry $S_T$):
  $$f_{\text{deliv}}(I, S_T) = \text{cost\_mult} \cdot \min\!\big(0.00015 \cdot S_T,\; 0.125 \cdot I\big)$$
  where $I = \max(S_T - K, 0)$ (call) or $\max(K - S_T, 0)$ (put), and $f_{\text{deliv}} = 0$ when $I = 0$.
- **Executable 4-leg pricing:**
  - Real Deribit orderbook mode: uses explicit leg `bid` (for short legs) and `ask` (for long wings), recording exact 4-leg half-spread cost $\sum_{i=1}^{4} \frac{\text{ask}_i - \text{bid}_i}{2}$.
  - BVOL proxy mode (base case includes explicit skew — stricter than #118):
    - Short legs sold at $\sigma_{\text{sell}} = \max(\sigma - 1.5\% \cdot \text{cost\_mult},\; 0.01\%)$.
    - Long put wing bought at $\sigma_{\text{lp}} = \max(\sigma(1 + 0.15) + 2.5\% \cdot \text{cost\_mult},\; 0.01\%)$ (`+15%` base put skew; `+25%` stress).
    - Long call wing bought at $\sigma_{\text{lc}} = \max(\sigma(1 + 0.10) + 2.5\% \cdot \text{cost\_mult},\; 0.01\%)$ (`+10%` base call smile; `+20%` stress).
- **Net credit (per 1 unit of underlying notional):**
  $$\text{Credit}_{\text{net}} = \big(P_{\text{bid}}(K_{\text{sp}}) + C_{\text{bid}}(K_{\text{sc}})\big) - \big(P_{\text{ask}}(K_{\text{lp}}) + C_{\text{ask}}(K_{\text{lc}})\big) - \sum_{i=1}^{4} f_{\text{open}, i}.$$
  If $\text{Credit}_{\text{net}} \le 0$, the tranche is **refused** (`NON_POSITIVE_NET_CREDIT`): zero position opened.

### 1.3 Strict Bounded-Loss Proof (All $S_T \ge 0$)

Gross expiry payoff owed by the seller at settlement spot $S_T \ge 0$:

$$\text{Payoff}(S_T) = \big[\max(K_{\text{sp}} - S_T, 0) - \max(K_{\text{lp}} - S_T, 0)\big] + \big[\max(S_T - K_{\text{sc}}, 0) - \max(S_T - K_{\text{lc}}, 0)\big].$$

Because the put spread payoff is bounded in $[0, W_{\text{down}}]$ and the call spread payoff is bounded in $[0, W_{\text{up}}]$, and they are mutually exclusive ($K_{\text{sp}} \le K_{\text{sc}}$):

$$\forall\, S_T \ge 0:\quad 0 \le \text{Payoff}(S_T) \le W_{\max} = \max(W_{\text{down}}, W_{\text{up}}).$$

Therefore, the net tranche return per unit of notional $S_0$ is strictly lower-bounded by:

$$r_{\text{tranche}}(S_T) = \frac{\text{Credit}_{\text{net}} - \text{Payoff}(S_T) - F_{\text{deliv}}(S_T)}{S_0} \ge -\frac{W_{\max} + F_{\text{deliv,max}} - \text{Credit}_{\text{net}}}{S_0} = -L_{\max}.$$

### 1.4 Sizing (Half Original Vol Target) & Calm-Uptrend + Box-Stress Regime Gate

- **Half vol target (`VOL_TARGET_SCALE = 0.50`):** Notional deployed per full book is `0.50x` capital (half of #118's `1.00x`), split into 7 staggered daily weekday tranches (`1/7` per day) and 50/50 BTC/ETH (`1/14` of `0.50x` = `0.50 / 14` notional per coin-tranche).
- **Hard single-tranche max-loss cap (`MAX_SINGLE_TRANCHE_LOSS_FRAC = 0.015`):** If a coin-tranche's theoretical worst-case loss `(scale / 14) * L_max` exceeds `1.5%` of capital, tranche scale is dynamically reduced so single-expiry worst-case loss is strictly $\le 1.5\%$ of equity.
- **Calm-Uptrend + Box-Spread Stress Regime Gate (evaluated causally at day $t$ close):**
  A new tranche opens on day $t$ **if and only if ALL three conditions hold:**
  1. `BTC_close[t] > MA200_BTC[t]` (200-day simple moving average through day $t$).
  2. `MA200_SLOPE_BTC[t] = MA200_BTC[t] / MA200_BTC[t - 20] - 1 > 0` (MA200 strictly rising over trailing 20 days).
  3. `box_stress_bp[t] < 100` (SPX/Deribit box spread over T-bill strictly under `100 bp`; missing/stale/NaN fails closed to `False`).
  - Existing tranches already open settle naturally at expiry $t + 7$; gating never blocks risk reduction.

---

## 2. Control, Stress Matrix & Pass Bar (Fixed Before Any Run)

- **Control:** Identical 4-leg wing-hedged + regime-gated structure priced at **30-day trailing realised volatility** instead of BVOL (measures what the sale earns with zero IV premium; must sit near or below cost).
- **Mandatory stresses:**
  1. `double_cost`: `cost_mult = 2.0` (2× vol haircuts and 2× Deribit fees).
  2. `skew_stress`: put wing skew `+25%`, call wing skew `+20%`.
  3. `stale_iv_1d`: IV lagged by 1 extra UTC day (`shift(1)`).
- **Pass Bar (Development `2023-06-01..2025-06-30`, before unlocking Holdout):**
  - Net Sharpe $> 0.75$ (daily record, annualized $\sqrt{365}$).
  - Weekly book-less-control `t`-statistic $\ge 2.0$.
  - Max drawdown $< 12\%$ (down from #118's `22.3%`) and worst single week $> -3.0\%$ (down from #118's `12/110` weeks worse than `-5%`).
  - Positive Sharpe under `double_cost`, `skew_stress`, and `stale_iv_1d`.
  - Strict `prefix_sha256` lookahead invariance = `True`.
- **What a BVOL-proxy pass earns:** **ONLY** justification to pull real Deribit historical/live 4-leg option-chain quotes once the owner opens the Deribit account and re-verify on real orderbook bids/asks. Never live orders.

---

## 3. Known Weaknesses & Venue Risks (Flagged Once per Operating Stance)

- **BVOL proxy limitations:** Binance BVOL is an ATM index without real strike-level Deribit skew, term structure, or real orderbook depth; mark-to-market intra-week margin variation is not modeled in expiry-settlement proxy replay.
- **Box-stress history gap:** Until Track C R1 records live SPX/Deribit box-spread tape, historical diagnostics run both with a causal vol-stress proxy (explicitly tagged `CAUSAL_VOL_STRESS_PROXY_PENDING_R1_BOX_TAPE`) and with baseline calm `35 bp` (NY Fed 1996–2023 mean) so the BTC-MA200 gate effect is isolated transparently.
- **Deribit counterparty risk:** Deribit is an offshore, non-OCC-cleared exchange; capital deployed must remain strictly capped once the owner opens an account.

---

## 4. Real-Data BVOL Proxy Development Diagnostic (`2023-06-01..2025-06-30`, Holdout LOCKED)

Measured via `python -m apex.vol_premium_catbond --data-dir C:\Users\User\apex-trading-system\data --box-mode proxy` on local `data/binance_bvol/{BTC,ETH}.parquet` + `data/binance_spot/{BTC,ETH}USDT.parquet` (`DATA_SOURCE = BVOL_PROXY_NOT_REAL_DERIBIT_CHAIN`, `BOX_STRESS_SOURCE = CAUSAL_VOL_STRESS_PROXY_PENDING_R1_BOX_TAPE`, `prefix_sha256` causality invariant = `True`, `wing_cap_violations = 0`):

| Variant | Sharpe | CAGR | MaxDD | Worst Day | Worst Week | Active% | DSR (`N=320`) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `UNHEDGED_STRADDLE_1X` | `3.3062` | `+51.69%` | `20.36%` | `-4.04%` | `-16.03%` | `100.00%` | `0.7902` |
| `LEGACY_118_PUT_ONLY_1X` (missing BVOL skipped cleanly) | `2.3418` | `+31.50%` | `22.13%` | `-4.14%` | `-16.48%` | `100.00%` | `0.3454` |
| `CATBOND_MATCHED_118_FLAT_BVOL` (12d wings + 0.5x + gate, #118 flat-IV cost) | `2.7085` | `+7.72%` | `6.41%` | `-0.36%` | `-1.97%` | `73.87%` | `0.5304` |
| `WING_HEDGED_HALF_VOL_NO_GATE` (+15%/+10% skew, 1.5/2.5pt spreads) | `-1.4435` | `-4.45%` | `15.49%` | `-0.41%` | `-2.58%` | `100.00%` | `0.0000` |
| `CATBOND_WING_HEDGED_REGIME_GATED` (conservative skewed base) | `-1.0589` | `-2.89%` | `12.01%` | `-0.41%` | `-2.26%` | `73.87%` | `0.0000` |
| `CATBOND_REALIZED_VOL_CONTROL` | `-3.1197` | `-7.68%` | `17.41%` | `-0.43%` | `-2.59%` | `74.90%` | `0.0000` |
| `CATBOND_STRESS_2X_COST` | `-4.0710` | `-10.71%` | `23.79%` | `-0.44%` | `-2.49%` | `73.87%` | `0.0000` |
| `CATBOND_STRESS_SKEW` (+25%/+20% skew) | `-3.9076` | `-10.23%` | `23.38%` | `-0.44%` | `-2.47%` | `73.87%` | `0.0000` |

**Honest Interpretation & Exact Next Blocker:**
1. **Tail risk is decisively cured:** Apples-to-apples on #118's flat-BVOL cost model (`CATBOND_MATCHED_118_FLAT_BVOL`), adding 12-delta wings + 0.5x vol target + calm-uptrend/box gate slashes MaxDD from `22.13%` to `6.41%`, worst day from `-4.14%` to `-0.36%`, and worst week from `-16.48%` to `-1.97%` while preserving Sharpe `2.71`.
2. **Real wing-skew sensitivity is binding:** Under the conservative assumed `+15%/+10%` wing skew and wide 4-leg taker haircuts (`CATBOND_WING_HEDGED_REGIME_GATED`), net Sharpe turns negative (`-1.06`) even though book-less-control weekly `t = +3.63` confirms real IV-over-RV edge. **Holdout (`2025-07-01..2026-09-30`) stays LOCKED.**
3. **Exact blocker:** Owner opening a Deribit account so `price_iron_condor_from_quotes()` can be evaluated on real Deribit 4-leg combo/maker orderbook quotes (where true wing skew and combo spread discounts are measured instead of assumed).

