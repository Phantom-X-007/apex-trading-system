# Pre-Registration: Weather Derivatives Ensemble Pricer (I2 — Polymarket & Kalshi)

- **Status:** Pre-registered before any real-data run (`docs/pending/weather_markets_i2.md`; awaits code-owner merge into `docs/HL_EDGE.md` and `apex/trials.py`).
- **Current firm trial count:** `REGISTRY_TRIALS = 320` (`apex/trials.py`). Proposed increment upon merge: **+1 trial** (`weather_ensemble_i2` across daily station temperature/precipitation binary buckets).
- **Module:** `apex/weather_markets.py` (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
- **Source specification:** `docs/APEX_MASTER_STRATEGY.md` Section 7 (I2 Weather Derivatives) and Section 15 (Track A #2).
- **Venue/Compliance Note (flagged once per Operating Stance):** Kalshi requires a US entity; Polymarket has jurisdiction restrictions. Research and shadow scoring run on recorded public quotes and free archived meteorological forecasts; account opening and real-money authorization belong strictly to the owner.

---

## 1. Core Mechanism

Daily station high-temperature and precipitation binary markets on Polymarket and Kalshi are frequently priced by retail flow anchored to single deterministic weather apps, while professional meteorological ensembles (NOAA GFS 31-member, NOAA NBM probabilistic guidance, ECMWF ENS 51-member open data) provide calibrated empirical distributions over exact settlement station buckets. Because daily weather markets resolve independently every 24 hours across multiple stations, the sample accumulates rapidly compared with macro event studies.

---

## 2. Math Specification

### 2.1 Strict Forecast & Quote Causality (Fail-Closed)
Every model run carries its UTC synoptic cycle timestamp `forecast_run_utc` (parsed strictly as UTC epoch ms) and publication availability timestamp `forecast_available_ts_ms`:
$$\text{forecast\_run\_ts\_ms} < \text{decision\_ts\_ms} < \text{settlement\_ts\_ms}$$
$$\text{forecast\_run\_ts\_ms} \le \text{forecast\_available\_ts\_ms} \le \text{decision\_ts\_ms}$$
- **Staleness guards:**
  - `decision_ts_ms - forecast_run_ts_ms <= max_forecast_age_ms` (default `12h` = `43_200_000` ms).
  - `decision_ts_ms - quote_ts_ms <= max_quote_age_ms` (default `60s` = `60_000` ms) and `quote_ts_ms <= decision_ts_ms`.
- All prices, probabilities, fees, temperatures, and sizes use exact `decimal.Decimal` (50-digit context); floats, booleans, `NaN`, and `Inf` fail closed.

### 2.2 Complete Bucket Partition & Probability Conservation
A weather market specifies $K \ge 2$ contiguous, non-overlapping buckets covering $(-\infty, +\infty)$:
- Bucket 0: `lower_bound = None`, `upper_bound = u_0` covering $(-\infty, u_0)$
- Interior buckets $k$: `[l_k, u_k)` with `l_k == u_{k-1}` and `l_k < u_k`
- Bucket $K-1$: `lower_bound = l_{K-1}`, `upper_bound = None` covering $[l_{K-1}, +\infty)$

For model $m$ with normalized weight $w_m > 0$ ($\sum_m w_m = 1$) and $N_m \ge 5$ finite ensemble members $\{x_{m,1}, \dots, x_{m,N_m}\}$:
$$p_{m,k} = \frac{1}{N_m} \sum_{j=1}^{N_m} \mathbf{1}[x_{m,j} \in B_k], \qquad p_{\text{ens}, k} = \sum_m w_m \, p_{m,k}$$

Probabilities are quantized to `1e-12` with any repeating-decimal rounding residual (at most $K \cdot 10^{-12}$) absorbed onto the highest-mass bucket so that exact probability conservation holds bit-for-bit:
$$\sum_{k=1}^{K} p_{\text{ens}, k} = \text{Decimal("1")}$$

### 2.3 Net Edge After Venue Fees
For each bucket $k$ with executable Polymarket/Kalshi asks `yes_ask`, `no_ask` $\in (0, 1)$ and explicit per-share venue fee + slippage `yes_fee`, `no_fee` $\ge 0$:
$$\text{edge}_{\text{YES}, k} = p_{\text{ens}, k} - \text{yes\_ask}_k - \text{yes\_fee}_k$$
$$\text{edge}_{\text{NO}, k} = (1 - p_{\text{ens}, k}) - \text{no\_ask}_k - \text{no\_fee}_k$$

Select the side with higher edge if $\text{edge} \ge \text{min\_edge}$ (default `0.04` = 400 bp), total cost $c = \text{ask} + \text{fee} < 1$, and displayed ask liquidity $\ge \text{min\_liquidity\_usd}$.

### 2.4 Fractional Kelly Sizing with Hard Caps
For a binary contract paying `$1` on win at total cost $c = \text{ask} + \text{fee}$, exact full Kelly fraction of bankroll is:
$$f^* = \frac{p_{\text{win}} - c}{1 - c} = \frac{\text{edge}}{1 - c}$$
Fractional Kelly size (`kelly_fraction = 0.25` default):
$$\text{size\_usd} = \min\!\Big(\text{bankroll\_usd} \cdot \text{kelly\_fraction} \cdot f^*,\; \text{liquidity\_usd} \cdot \lambda_{\text{liq}},\; C_{\text{bucket}},\; C_{\text{market\_rem}},\; C_{\text{day\_rem}}\Big)$$
where buckets within a market (and markets within a daily slate) are allocated deterministically in descending order of net edge so `per_bucket_cap_usd`, `per_market_cap_usd`, and `per_day_cap_usd` are never exceeded.

### 2.5 Calibration & Brier Score Tracking
Across resolved markets $t = 1, \dots, T$:
$$\text{Brier}_{\text{ens}} = \frac{1}{T} \sum_{t=1}^{T} \frac{1}{K_t} \sum_{k=1}^{K_t} (p_{\text{ens}, t, k} - y_{t,k})^2, \qquad \text{BSS} = 1 - \frac{\text{Brier}_{\text{ens}}}{\text{Brier}_{\text{market}}}$$
where $\text{Brier}_{\text{market}}$ scores the normalized market-implied probabilities at the same `decision_ts_ms`. Positive Brier Skill Score ($\text{BSS} > 0$) proves forecast calibration beats the market before betting.

---

## 3. Data Contract (Forecasts & Prediction Markets)

| Dataset | Required Fields | Clock & Availability Rule | Source |
|---|---|---|---|
| `weather_forecasts` | `station_id, metric, unit, model_name, forecast_run_utc, forecast_available_ts_ms, target_date_utc, member_values[]` | `forecast_run_ts_ms <= forecast_available_ts_ms <= decision_ts_ms < settlement_ts_ms`; age `<= 12h` | NOAA NOMADS GFS/NBM archive, ECMWF Open Data |
| `weather_quotes` | `market_id, station_id, venue, settlement_ts_ms, bucket_id, lower_bound, upper_bound, yes_ask, no_ask, yes_liquidity_usd, no_liquidity_usd, yes_fee, no_fee, quote_ts_ms` | `quote_ts_ms <= decision_ts_ms`; age `<= 60s`; complete contiguous partition | Polymarket CLOB / Kalshi public market book |
| `weather_resolutions` | `market_id, station_id, target_date_utc, official_observed_value, winning_bucket_id, settlement_ts_ms` | Official NWS CLI / ASOS settlement report | NWS Daily Climate Report (CLI) |

---

## 4. Control, Pass Bar & Known Weaknesses

- **Control:** Random bucket / market-implied-weighted selection at the same decision timestamps and fees (expected net return $\approx -\text{fees}$).
- **Development pass bar:** $\ge 100$ resolved station-day markets, $\text{BSS} > 0$, net ROI > `0` at 1x and 2x venue fees, positive with 1-cycle (6h) delayed forecasts, Sharpe > `0.75`, max drawdown < `25%`, DSR > `0.90` at firm `REGISTRY_TRIALS`.
- **Holdout (opened once):** Net Sharpe > `0.50`, $\text{BSS} > 0$, positive at 2x fees.
- **Known weaknesses:** Station microclimate bias vs gridded NWP pixels (especially coastal / urban-heat-island airports like NYC Central Park / LGA / Miami), official NWS CLI rounding conventions (whole °F integer truncation vs nearest), and thin orderbook liquidity capping scalable capital per station-day.
