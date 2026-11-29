# Pre-Registration & Math Spec: Session Desk (S1–S3) + Maker-Only `hour_season` Re-Run

**Status:** DRAFT pre-registration specification (Wave 21-C, Track D + Track F #7). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source strategy:** `docs/APEX_MASTER_STRATEGY.md` Section 13 (V10: Session Desk S1–S3, Lou, Polk & Skouras JFE 2019) & Section 14C Top-10 #7 (`hour_season` Cluster 241 maker-only re-run).
- **Implementation target:** [`apex/sessions/session_desk.py`](../../apex/sessions/session_desk.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.session_desk.v1"`).
- **Verification suite:** [`tests/test_rate_and_session_desks.py`](../../tests/test_rate_and_session_desks.py).
- **DSR discipline (`GROUND_TRUTH.md` §5):** Imports `REGISTRY_TRIALS` directly from `apex.trials` (never hardcoded) with firm cross-trial Sharpe SD `FIRM_SR_SD = 0.91`.

---

## 0. Timestamp, Cost, and Causality Invariants

1. **Closed-bar naive UTC timestamps (`GROUND_TRUTH.md` §2):** Every OHLCV bar is labelled by its naive UTC open timestamp $t$ and closes at $t + \Delta t$. A bar's return is $r_t = O_{t + \Delta t} / O_t - 1$ (next-open to next-open, matching `apex/hour_season.py`) or $r_t = C_t / C_{t-\Delta t} - 1$ when open is absent (`data/hourly/hours`, `data/live_hl`), strictly requiring exact contiguous step $\Delta t$ (gaps produce `NaN`, never bridged across holes).
2. **Exact `decimal.Decimal` cost & sizing validation:** Fee schedules, funding adjustments, position sizing, and gate checks use `decimal.Decimal` with fail-closed validation (rejects `NaN`, `Inf`, negative prices, `float` where `Decimal` parameters are required, and non-monotonic timestamps).
3. **Zero mid fills & explicit maker-execution realism (`GROUND_TRUTH.md` §6.2):**
   - Crypto perp fee tiers evaluated side-by-side (per side, on every unit of turnover $|w_t - w_{t-1}|$):
     - **Gross:** `0.0 bp`/leg (diagnostic baseline only; gross-only edges are explicitly labelled `"REAL_BUT_UNTRADEABLE"`).
     - **Taker (HL base):** `4.5 bp`/leg (plus Binance base `5.0 bp`/leg reference).
     - **Maker-Only (HL base):** `1.5 bp`/leg (post-only ALO entry and exit).
     - **Maker-Only (VIP / 0 bp tier):** `0.0 bp`/leg (reported alongside a mandatory `+1.0 bp`/leg maker adverse-selection / missed-fill sensitivity so `2x cost` stress on a `0 bp` fee tier is never vacuously zero!).
   - HL `xyz:` builder perp fee tiers (`GROUND_TRUTH.md` §1.1, `apex/hl_xyz.py`):
     - **Growth mode:** `0.3 bp`/leg maker, `0.9 bp`/leg taker (+ volume-rank slippage: top 10 = `1 bp`, 11–30 = `3 bp`, rest = `8 bp`).
     - **Standard mode (stress of growth-mode exit):** `3.0 bp`/leg maker, `9.0 bp`/leg taker.
4. **Funding sign convention (`GROUND_TRUTH.md` §1.1–§1.2):** Long pays `rate * notional` when `rate > 0`; short receives. A position pays settlements strictly AFTER entry and UP TO exit (`(entry, exit]`); the settlement at the entry instant is never paid. Missing funding coverage is reported explicitly (`funding_covered_pct`).
5. **Mandatory stresses & controls (Section 13 pass bar):**
   - **1-bar late stress:** Delay every signal / schedule by `+1` bar.
   - **2x cost stress:** Double all per-leg trading costs (`2 * side_bp`; for `0 bp` VIP tier, stress at `1.0 bp`/leg adverse-selection drag).
   - **Random-session control:** `N = 200` deterministic random session/hour schedules (seed `20261129`) with the exact same number of long and short active periods as the evaluated strategy, passed through the identical execution and funding engine.
   - **Causality proof (`prefix_sha256`):** Mutating all bars strictly after any cutoff date `t_cut` MUST leave the canonical SHA-256 digest of all signals/weights on `t <= t_cut` bit-for-bit identical (`hmac.compare_digest`).

---

## 1. Module Specifications

### 1.1 S3 — Crypto Session Decomposition & Track F #7 `hour_season` Maker-Only Re-Run

#### Fixed Session Definitions (Registered Prior to Real-Data Execution)
All hours are UTC bar-open hours (`0..23`):
- **`asia_00_08_utc`:** Hours `00..07` UTC (8 h/day).
- **`europe_08_13_utc`:** Hours `08..12` UTC (5 h/day).
- **`us_13_21_utc`:** Hours `13..20` UTC (8 h/day).
- **`late_us_21_24_utc`:** Hours `21..23` UTC (3 h/day).
- **`hour_season_21_22_utc`:** Hour `21` UTC (`21:00–22:00 UTC`, 1 h/day — the specific drift window identified in Cluster 241 / Section 14C).
- **`us_cash_open_window`:**
  - On 1-minute data: exact DST-aware NYSE open hour `09:30–10:30 ET` on non-holiday weekdays (`13:30–14:30 UTC` EDT / `14:30–15:30 UTC` EST).
  - On 1-hour data: `13:00–15:00 UTC` weekdays (hours `13, 14` UTC, spanning DST open).
- **`us_cash_close_window`:**
  - On 1-minute data: exact DST-aware NYSE close hour `15:00–16:00 ET` on non-holiday weekdays (`19:00–20:00 UTC` EDT / `20:00–21:00 UTC` EST).
  - On 1-hour data: `19:00–21:00 UTC` weekdays (hours `19, 20` UTC, spanning DST close).
- **`funding_pre_settle_utc`:** Hours `23, 07, 15` UTC (hour immediately preceding Binance 8h settlements `00/08/16 UTC`).
- **`funding_post_settle_utc`:** Hours `00, 08, 16` UTC (hour immediately following Binance 8h settlements).
- **`weekend_utc`:** Saturday `00:00 UTC` through Sunday `23:59 UTC` (48 h/week).
- **`weekday_utc`:** Monday `00:00 UTC` through Friday `23:59 UTC` (120 h/week).

#### Real Local Datasets & Coverage Disclosure
1. **BTC & ETH 6.75-year hourly (`data/hourly/hours/{BTCUSDT,ETHUSDT}.parquet`):** `2020-01-01` to `2026-09-30` (59,160 bars each).
2. **10-Coin 1-minute precision (`data/m1/{ADA,AVAX,BNB,BTC,DOGE,ETH,LINK,SOL,SUI,XRP}.parquet`):** `2024-01-01` to `2026-09-30` (1,445,760 1m bars/coin) plus **`data/m1_oos/{BTCUSDT_1m,ETHUSDT_1m}.parquet`** (`2026-10-01` to `2026-11-07`, 54,720 1m bars/coin — strictly post-Sep-2026 out-of-sample!).
3. **Top-50+ Crypto Hourly (`data/lab/build` [31 coins, 2024–2025] + `data/lab/fresh2` [30 additional coins, 2020–2026] = 61 distinct perps; `data/lab/test` [14 coins, 2020–2023]; `data/lab/y2026` [20 coins, 2026-01..2026-10]; `data/live_hl` [30 HL coins, 2026-04..2026-11]):** Top-50 basket formed by equal-weight 1/N over present coins (exact coin count and missing-hour ratios reported honestly).
4. **Funding alignment:** Real Binance settlement records (`data/funding/`, `data/funding_raw/`) and HL hourly funding (`data/live_hl/*_funding.parquet`).

#### Track F #7 — Maker-Only `hour_season` Re-Run Protocol
- Preserves Cluster 241's exact learning rule (`apex/hour_season.py`): learn per-hour $t$-stats on `build` (`2024-01..2025-12`), select long hours with $t > 2.0$ (top 3 by mean) and short hours with $t < -2.0$ (bottom 3 by mean) for `basket`, `BTC`, and `ETH`.
- Re-evaluates across cost tiers: Gross (`0 bp`), Taker (`4.5 bp`/leg), Maker Base (`1.5 bp`/leg), and Maker VIP (`0.0 bp`/leg + `1.0 bp` adverse-selection stress), with 1-bar late and 2x cost stresses plus 200-draw random-hour control.
- **Holdout Integrity Notice (`GROUND_TRUTH.md` §5):** Because `data/lab/y2026` was already opened in Cluster 241, `y2026` metrics are reported strictly as **diagnostic (not a clean holdout)**; fresh OOS check is run on `data/m1_oos` (`2026-10-01..2026-11-07`, post-build/post-y2026 window) and `data/live_hl` (`2026-04..2026-11`), and any pass requires a new **forward paper record** starting from registration date onward!

---

### 1.2 S1 — Hyperliquid `xyz:` 24/7 Stock Perps Overnight vs Intraday

- **Mechanism:** Lou, Polk & Skouras (JFE 2019) find equity returns accrue primarily overnight (cash close to cash open) while intraday returns mean-revert or drag. Hyperliquid `xyz:` US stock perps trade 24/7, enabling continuous overnight + weekend holding without US stock market open-auction gaps, at maker fees (`0.3 bp` growth / `3.0 bp` standard), subject to hourly funding and off-hours oracle drift.
- **Universe:** US single-stock & US index `xyz:` builder perps from `data/hl/xyz/` filtered strictly via `apex/venue_calendar.py:is_us_stock` (excluding commodities, FX, Asian stocks, and pre-IPO names in `NOT_US_STOCK`).
- **Session Split (`America/New_York`, DST-aware with NYSE holidays & early closes):**
  - **Intraday (US cash session):** `09:30–16:00 ET` (`13:00 ET` on early-close days), weekdays excluding NYSE holidays.
  - **Overnight + Weekend:** `16:00–09:30 ET` weekdays + all Saturday/Sunday + NYSE holidays.
  - **Granularity Disclosure:** Pure S1 engine supports exact 1m/1h bar boundaries; when executed on local `data/hl/xyz/h4` (4-hour UTC bars `00, 04, 08, 12, 16, 20`), bars overlapping NYSE core cash hours (`12:00` and `16:00` UTC open) are classified intraday and `20:00, 00:00, 04:00, 08:00` UTC + weekends are classified overnight, with this 4h boundary approximation explicitly reported alongside `oracle_stale_off_hours = True` warning (`GROUND_TRUTH.md` §1.1).
- **Strategies Compared:** `overnight_only` (`+1` overnight/weekend, `0` intraday), `intraday_only` (`+1` intraday, `0` overnight), and `buy_and_hold` (`+1` always), net of exact hourly `xyz` funding (`data/hl/xyz/funding/*.parquet`) and maker/taker fees.
- **Survivorship Caveat (`apex/hl_xyz.py:61`):** HL retains no candles for delisted `xyz:` markets; historical `xyz` tests observe survivors only and must be validated forward on paper before any capital allocation.

---

### 1.3 S2 — Cross-Sectional Tug-of-War (Lou, Polk & Skouras, JFE 2019)

- **Mechanism:** Stocks with strong trailing 12-month overnight returns exhibit persistent overnight continuation (retail/close-to-open demand) paired with intraday reversal (institutional daytime selling).
- **Exact Causal Signal (computed at close of trading day $d$):**
  For each eligible asset $i$ with at least `min_obs` (default `252` trading days for full 12m; `min_obs = 60` configurable for shorter `xyz` inception histories, explicitly flagged when `< 252`) closed prior overnight returns:
  $$S_{i,d} = \prod_{k = d - L + 1}^{d} \big(1 + r^{\text{ON}}_{i,k}\big) - 1, \qquad L = 252.$$
- **Portfolio Construction (applied strictly to day $d+1$, zero lookahead):**
  - Rank eligible cross-section by $S_{i,d}$ descending; select top quantile $q = 0.30$ (at least 1 asset; tie-broken deterministically by asset symbol ascending).
  - **Overnight leg ($d \to d+1$):** Equal-weight LONG top-$q$ overnight winners ($+1 / N_{\text{top}}$).
  - **Intraday reversal leg (day $d+1$ cash hours):** Equal-weight SHORT top-$q$ overnight winners ($-1 / N_{\text{top}}$) where the tug-of-war reverses.
  - **Variant tracking:** Also reports `overnight_long_only`, `intraday_short_only`, and `combined_tug_of_war` (long overnight + short intraday) net of maker/taker fees and funding.
- **Causality & Shuffled-Label Proof:**
  - `prefix_sha256` invariance over all dates $\le d_{\text{cut}}$ under arbitrary future mutation on $d > d_{\text{cut}}$.
  - Shuffled-label control: randomly permuting cross-sectional ranks across names on each day yields zero expected alpha.

---

## 2. Pass Bar (Fixed Before Any Run)

Per `docs/APEX_MASTER_STRATEGY.md` Section 13 & `docs/GROUND_TRUTH.md` §5:
1. **Net positive after full realistic costs** (fees + spread/slippage + exact venue funding).
2. **Development Sharpe $\ge 0.75$** (holdout / forward Sharpe $\ge 0.50$).
3. **Both stresses positive:** `1-bar late Sharpe > 0` AND `2x cost Sharpe > 0`.
4. **Beats random-session control:** `strategy_sharpe > control_p95` (200 draws) AND `> control_mean + 2 * control_std`.
5. **Max drawdown $< 25\%$**, at least `100` active trading days/events, and **DSR reported using `apex.trials.REGISTRY_TRIALS`**.
6. **Gross-only classification:** Any session with positive gross return ($t > 2$) that turns negative net of realistic maker/taker costs is explicitly classified as `"REAL_BUT_UNTRADEABLE"` — never forced through with looser bars.

---

## 3. Proposed Trials (Upon Owner Merge)

- **S1 (`session_s1_xyz_overnight`):** 1 trial (overnight vs intraday on HL `xyz:` US stocks).
- **S2 (`session_s2_tug_of_war`):** 1 trial (cross-sectional 12m overnight rank, long overnight / short intraday).
- **S3 (`session_s3_crypto_sessions` + Track F #7 `hour_season` maker-only):** 3 trials (`basket`, `BTC`, `ETH` maker-only re-run + session decomposition).
- Total proposed upon merge: **5 trials** (authoritative `REGISTRY_TRIALS = 320` remains untouched in this Lane A draft).
