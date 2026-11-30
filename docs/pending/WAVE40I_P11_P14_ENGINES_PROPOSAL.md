# Wave 40-I: Pillar `P14` (HL-tradable Kalman / OU stat-arb) and Pillar `P11` (weather ensemble, cross-venue guard, `H16` latency scorer): Specs, Cost Models, Hard Lines Check and Honest Results

**Status:** DRAFT proposal, Pure Lane A, shadow only (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`). This is **NOT a registration**: `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS = 320`) are untouched, and the firm trial count only moves when the main agent merges a registration. Nothing here earns capital; a pass of any bar below would earn a forward paper run. Per `docs/GROUND_TRUTH.md` section 5, new trials are proposed in `docs/pending/<name>.md` (this file) and only the main agent merges them into `docs/HL_EDGE.md`.

- **`P14` implementation:** [`apex/hl_tradable_kalman_statarb.py`](../../apex/hl_tradable_kalman_statarb.py) (`SCHEMA = "apex.hl_tradable_kalman_statarb.v1"`, `build_hl_kalman_statarb_snapshot(*, data_dir, state_dir, now_ms)`, `verify_hl_kalman_statarb_snapshot(doc)`).
- **`P11` implementation:** [`apex/prediction_weather_live_edge.py`](../../apex/prediction_weather_live_edge.py) (`SCHEMA = "apex.prediction_weather_live_edge.v1"`, `build_prediction_weather_edge_snapshot(*, state_dir, now_ms)`, `verify_prediction_weather_edge_snapshot(doc)`).
- **Verification:** [`tests/test_wave40i_p11_p14_engines.py`](../../tests/test_wave40i_p11_p14_engines.py).
- **Why these two:** the 16-pillar audit (`state/estate_verticals_gap_audit.json`) scored `P11` at 39 % and `P14` at 54 %, and Wave 40-B's `F01`-`F08` specifications lift neither (`PILLARS_NOT_ADDRESSED = ("P11", "P12", "P14")`). `P12` is not part of this wave.
- **Measured:** 2026-11-30 on this PC's `data/` lake and `state/`, replayed at `now_ms = 1796045590000`. `P14` `snapshot_sha256 = 3b3c6319a26aacc19428d64d15e0f51c2fdd8c4485b7a0de217e8d0879cc7e93` (18.9 KB); `P11` `snapshot_sha256 = 899900f14b63a95452da19cf21d7b63c14e0c37d524b5129d4d951c45ed655c5` (11.5 KB). Both verify, both carry zero floats on the wire.

## Headline (read this first)

| | `P14` Kalman / OU stat-arb | `P11` weather, cross-venue guard, `H16` |
|---|---|---|
| Engine built, exact `Decimal` wire, causal `prefix_sha256` proof with a leaky negative control | **Yes** | **Yes** |
| Real data on this PC | Hyperliquid's own daily candles, volume, funding, `2023-06-13` to `2025-06-30` | `state/weather_markets.json`, `state/usd_rate_map.json`, one fresh state |
| Verdict | **`FAILS_PRE_REGISTERED_BAR`**: basket net Sharpe **-1.57**, out of sample **-1.62**, 22 trades, **before cost -1.52** | No edge is claimed: the live state is **not** `live_public`, cross-venue pairs are all `HOLD_RESOLUTION_RISK`, no resolved history exists |
| What the finding is worth | The pairs lose gross, not because of cost. It reproduces the registry's earlier stat-arb failures on a stricter universe | The fail-closed gates fire on the real files; the recorder's own sizing is more aggressive than a calibrated one |

The finding is as useful as a pass would have been. Every number below is read from the snapshots, not written by hand.

## 0. Ground-truth invariants and study discipline

1. **Exact decimal on the wire (`docs/GROUND_TRUTH.md` section 0.2).** Research statistics use floats inside numpy; every value that leaves either module is a `Decimal` string and `canonical_json` raises on any float. `bool`, `None`, `float`, NaN, Inf, non-positive where positivity is required, stale, future-dated, crossed or malformed inputs fail closed. Neither module changes the process-wide decimal context.
2. **No protected file is touched.** `docs/HL_EDGE.md`, `apex/trials.py`, `tests/test_evidence_laneD.py` and `apex/live/*` are read, never edited or imported (`apex.trials.REGISTRY_TRIALS` is a read-only import in `P14`, for the deflated Sharpe). Four new files only.
3. **Holdouts stay unopened.** `docs/GROUND_TRUTH.md` section 5 records the Hyperliquid-native split: development `2023-06-13` to `2025-06-30`, holdout `2025-07-01` onward (`HOLDOUT_START = "2025-07-01"` in `hl_edge.py`). `P14` clips every file at `2025-06-30` the moment it is read, and a test builds a synthetic lake whose post-holdout rows carry poison values (`1e9` prices, `1e6` funding) and proves none reaches memory. The only read of anything past the boundary is the DATE index of each candle file (never a price, volume or funding value) to tell a still-listed perp from a delisted one. `P11` reads no market history at all.
4. **Parameters fixed before the run.** Nothing is fitted. The in-sample and out-of-sample halves (boundary `2024-07-01`) are stability checks, not a fit-then-validate split. One parameter set is declared; the declared variant count is the **11** candidate pairs, so every reported DSR is deflated at `REGISTRY_TRIALS + 11 = 331`. If the main agent registers `P14`, the firm count rises by at most 11.
5. **Pairs and the universe were chosen without any return statistic.** Pairs are ecosystem ties (`L1_MAJORS`, `L1_ROTATION`, `ETH_L2`, `ETH_DEFI`, `MEME`, `AI`, `COSMOS_L1`). The only data looked at before the run was listing dates, to know which names exist. The universe is who is listed on Hyperliquid **today**, so it has **survivor** bias, which is stated on the wire (`universe.survivor_bias = true`).
6. **Costs (`docs/GROUND_TRUTH.md` section 1.1).** Hyperliquid base tier: perp taker 4.5 bp, maker 1.5 bp; slippage 2 bp on the ten largest by trailing 30-day volume, 6 bp otherwise (rank lagged one day). No mid fills. The `2x` stress uses taker 9 bp and maker 3 bp (the `3.0 / 9.0` standard schedule) and twice the slippage.
7. **Causal proof (`prefix_sha256`).** The harness permutes every finite value after a cut in every input and requires the output before the cut to be bit-identical, cutting at 60 % of the series and at up to eight position- or decision-change rows (cut = change row + 1). A deliberately leaky look-ahead is pushed through the same harness and must be detected, a **leaky variant of the real pipeline** must produce a digest mismatch, and a pipeline that never trades or decides is **vacuous and counts as a failure**.

   | Proof | `prefix_sha256` (60 % cut) | rows (prefix / total) | cuts | changes | leaky mismatches | input |
   |---|---|---:|---:|---:|---:|---|
   | `P14` Kalman / OU decision stack | `6718aab61c4c0b81f17d7fd2b3b250e988fd59fb8a1a618c01b194ace156dd2f` | 449 / 749 | 9 | 12 position changes | 1 | `REAL_DATA` (most active pair) |
   | `P11` `H16` latency scorer | `f611dd1e011fd597a5f0f8bb8bafde6401273082c89f4d5bf7328eacfed1e982` | 80 / 134 | 3 | 2 decision changes | 1 | `SYNTHETIC_FIXTURE` (no official-feed tape exists) |

## 1. `P14`: Hyperliquid-tradable Kalman / Ornstein-Uhlenbeck stat-arb

**The audit's exact gap:** *"Restrict the universe to what is actually tradable on Hyperliquid and run one registered residual book with maker-only entries."* This wave does the first half in code and measures the second half's strongest honest approximation.

### 1.1 Universe filter

A pair is accepted only when **both** legs are core Hyperliquid perps. With the local lake present, the verified universe is the lake's own `data/hl/d1` file list minus perps whose last candle is more than 30 days older than the lake's newest (179 perps; delisted names such as `AI`, `FTM` and `FTT` are reported and excluded). Without the lake a curated reference list is the fallback and `verified_against_lake` is `false`. Symbols are normalised exactly (`BTCUSDT`, `btc-perp`, `BTC/USDC:USDC` -> `BTC`; `1000PEPEUSDT` and `PEPE` -> `kPEPE`) and nothing is fuzzy-matched. Every rejection carries a reason code:

| Reason | Example from the snapshot |
|---|---|
| `LEG_NOT_IN_HL_PERP_UNIVERSE` (CEX-only coin) | `ETH/1INCH`, `SOL/ANKR`, `LDO/BAND` |
| `BUILDER_DEX_OR_SPOT_INDEX_NOT_CORE_PERP` | `BTC/xyz:AAPL`, `@107` |
| `SAME_LEG`, `MALFORMED_PAIR`, `DUPLICATE_PAIR` | unit-tested |

Result: **11 of 15** candidate pairs accepted (`BTC/ETH`, `SOL/AVAX`, `SOL/SUI`, `HYPE/SOL`, `ARB/OP`, `UNI/AAVE`, `LDO/ETH`, `LINK/ETH`, `DOGE/kPEPE`, `TAO/NEAR`, `INJ/SEI`), the 4 deliberate decoys rejected. The verifier refuses any result carried by a pair that is not in the accepted list.

### 1.2 Math specification

Let `y_t = ln P_Y,t` and `x_t = ln P_X,t`, both centred on their first valid bar. State `theta_t = [alpha_t, beta_t]` is a random walk with `Q = diag(1e-6, 1e-5)`; the observation is `y_t = alpha_t + beta_t x_t + eps_t`.

- **Predict, then innovate (prior state only):** `e_t = y_t - (alpha_{t|t-1} + beta_{t|t-1} x_t)`, `S_t = H P H' + R_t`, `z_t = e_t / sqrt(S_t)`.
- **Update:** Kalman gain, posterior state, **Joseph-form** covariance `P = (I - KH) P (I - KH)' + R K K'` (positive definite in float64, diagonal floored).
- **Lagged adaptive observation variance:** `R_{t+1} = clamp((1 - 0.02) R_t + 0.02 max(e_t^2 - 0.5 H P H', 1e-5), 1e-5, 0.25)`, applied from the next bar only, so bar `t`'s `z_t` never contains bar `t`'s own volatility.
- **OU half-life (rolling 60 bars, causal):** `e_k = c + phi e_{k-1} + zeta`, `HL = -ln 2 / ln phi` for `0 < phi < 1` (`phi <= 0` -> 0.0: faster than a bar, untradable; `phi >= 1` -> not mean-reverting).
- **Cointegration breakdown ratio:** `VR_t = S_t / S_base,t-1`; the slow baseline is **frozen** while `|z| >= 2.5` or `VR >= 3`, so a depeg or hack cannot hide itself by dragging its own baseline upward.
- **Entry** (decided at the bar close, filled at that close, earning the next bar): long spread at `z <= -2`, short at `z >= +2` (never beyond `|z| = 4`), only when `2 <= HL <= 30` bars, `VR <= 3`, `beta` in `[0.25, 4]`, and the expected reversion `max(0, |e| - 0.5 sqrt(S)) / (1 + beta)` pays **three** round trips. **Exit** at `|z| <= 0.5`, on the stop `|z| >= 4`, a `VR` breakdown, a `beta` excursion, a non-finite input, or 30 bars; a stop or breakdown starts a 5-bar cool-down (an off-by-one found by the tests: it first blocked four).
- **Sizing:** per $1 of gross notional, `Y` leg `1/(1 + beta)`, `X` leg `beta/(1 + beta)`, share counts fixed at entry. Equal-risk basket: capital per pair proportional to `1 /` trailing 60-day vol of that pair's unit-gross spread return, known one bar earlier.
- **Funding:** both legs, the bulk record's annualised rate `/ 365` per day; **a long pays a positive rate and a short receives it** (`docs/GROUND_TRUTH.md` section 1.1). A held position whose next price or funding print is missing is flattened at the last good close (fail closed). Prices before a coin's first positive daily volume are masked, not tradable.

### 1.3 Pre-registered pass bar (fixed before the run, never relaxed)

Basket net Sharpe `>= 0.75` over the development window; the later half (`2024-07-01` onward) `>= 0.5`; positive one bar late; positive at double cost; above the mean of 30 random-side controls through the same entries and exits; at least 30 trades. All six must hold.

### 1.4 Measured result (development window `2023-06-13` to `2025-06-30`, daily bars)

| Pair | Signal days | Trades (oos) | Avg hold (d) | Full Sharpe | OOS Sharpe | 2x cost | 1 bar late | Before cost | Control mean | z / HL / VR / beta funnel |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `BTC/ETH` | 689 | 6 (2) | 16.0 | -0.357 | -1.165 | -0.419 | -0.241 | -0.295 | -0.234 | 35 / 16 / 13 / 13 |
| `SOL/AVAX` | 689 | 2 (2) | 30.0 | 0.191 | 0.262 | 0.178 | 0.046 | 0.204 | -0.108 | 14 / 2 / 2 / 2 |
| `SOL/SUI` | 689 | 0 | | | | | | | | 318 / 261 / **0** / 0 |
| `HYPE/SOL` | 148 | 0 | | `INSUFFICIENT_HISTORY` | | | | | | 7 / 0 / 0 / 0 |
| `ARB/OP` | 689 | 1 (0) | 30.0 | -0.814 | | -0.825 | -1.635 | -0.803 | 0.203 | 25 / 4 / 4 / 4 |
| `UNI/AAVE` | 630 | 3 (1) | 13.0 | -0.667 | 0.137 | -0.679 | -0.758 | -0.654 | 0.078 | 17 / 13 / 9 / 9 |
| `LDO/ETH` | 689 | 2 (0) | 7.5 | -0.050 | | -0.115 | -0.111 | 0.015 | -0.178 | 38 / 23 / 9 / 9 |
| `LINK/ETH` | 689 | 4 (3) | 19.0 | -0.863 | -0.677 | -0.879 | -0.639 | -0.847 | -0.145 | 31 / 11 / 11 / 11 |
| `DOGE/kPEPE` | 689 | 3 (1) | 16.7 | -1.180 | -1.804 | -1.186 | -1.248 | -1.175 | 0.401 | 32 / 25 / 25 / 19 |
| `TAO/NEAR` | 438 | 0 | | | | | | | | 21 / 8 / 4 / **0** |
| `INJ/SEI` | 626 | 1 (1) | 30.0 | -0.258 | -0.338 | -0.273 | -0.291 | -0.244 | -0.063 | 60 / 24 / 6 / 6 |

Pair-level Sharpes rest on 0 to 6 trades and are not evidence either way. The funnel counts bars (a run of consecutive bars counts each bar); entries also need the cost gate and an empty book.

| Equal-risk basket (11 pairs, `2023-09-12` to `2025-06-30`, 658 days) | Value |
|---|---|
| Net Sharpe, full development / in sample / out of sample | **-1.569** / -1.511 / **-1.619** |
| t-stat (full / oos) | -2.106 / -1.619 |
| Max drawdown (full / oos) | 16.15 % / 9.55 % |
| CAGR | -8.58 % |
| DSR at 331 trials | 0.0000 |
| Trades (oos) / avg hold | **22** (10) / 18.0 days |
| Pairs in a position (mean) | 5.47 % |
| One bar late / 2x cost | -1.667 / -1.614 |
| **Before cost** (funding still charged) | **-1.522** |
| Maker-entry variant (optimistic upper bound, fill not modelled) | -1.548 |
| Random-side control (30 draws): mean / p95 | 0.020 / 1.261 |

**Verdict: `FAILS_PRE_REGISTERED_BAR`**, all six checks failed (`trades_ge_30` included).

### 1.5 Honest read

- **It is not a cost problem.** The before-cost Sharpe (-1.52) is almost the net Sharpe (-1.57) and the maker-entry upper bound barely moves it. The spreads kept going more often than they came back. That reproduces `docs/HL_EDGE.md` cluster 245 (`pairs_arb`), clusters 254 and 255 (`xa_pairs`, `xa_pairs_gated`, which "fail before cost, so this is not a cost problem"), cluster 76 (`pca_statarb`, 1.21 before cost, 0.30 after) and `hl_statarb`, now on a strictly Hyperliquid-tradable universe with Hyperliquid's own prices and funding.
- **The gates behave as designed.** `HYPE/SOL` and `TAO/NEAR` carry negative or near-zero hedge ratios (no pair), `SOL/SUI` is blocked by the breakdown ratio on every bar, and the funnel shows where each pair's candidates die. The thin trade count (22) is the cost of requiring a real half-life, a healthy variance ratio and a hedge ratio in bounds on top of a 2-sigma entry on daily bars.
- **The engine itself is sound.** On a seeded spread that truly reverts (`phi = 0.9`, true `beta = 1.3`) it recovers `beta` to 1.34, earns before cost (Sharpe 2.6), costs only subtract, the random-side control cancels exactly without costs and funding, and the long side is the exact negative of the short side. The sign and the P&L accounting are therefore not the reason it loses on real prices.
- **What is NOT claimed.** No opposite-rule (spread momentum) test was run: doing it after seeing this result would be a post-hoc fit, and `docs/HL_EDGE.md` section 72 already notes the opposite rule is untried on those dates. Intraday bars were not used because no Hyperliquid history inside the development window exists at finer than daily resolution on this PC (`data/live_hl` begins `2026-04-14`, inside the holdout).
- **A pass would still need** the registered holdout, a forward paper run and a maker-queue measurement on the tape; none is attempted here.

### 1.6 Pre-registration text if the owner wants this registered (not merged by this PR)

> **Cluster N: `hl_kalman_pairs`**, registered before any holdout read. Eleven ecosystem pairs fixed by economic tie, both legs core Hyperliquid perps. Daily bars, 2-state Kalman hedge with `Q = diag(1e-6, 1e-5)`, `R_init = 4e-3`, `lambda = 0.02`; entry `|z| >= 2` (stop 4), exit 0.5, half-life 2 to 30 bars, `VR <= 3`, reversion `>= 3` round trips; HL base fees, rank slippage, both legs' funding. Development `2023-06-13` to `2025-06-30`, holdout `2025-07-01` onward **not read**. Bar: net Sharpe `>= 0.75`, oos half `>= 0.5`, positive a bar late and at double cost, above 30 random-side controls, `>= 30` trades. Result on development: **fails** (basket -1.57), holdout stays locked. Firm trial count: the main agent decides between `+1` (one cluster) and `+11` (eleven declared pairs); the DSR above uses the conservative 331.

## 2. `P11`: weather ensemble, cross-venue guard, `H16` latency scorer

**The audit's exact gap:** *"Switch the weather recorder to a live public feed and store every market through resolution to measure calibration."* That is a data-collection task this PR cannot do from an offline module. What it can do, and does, is build the three engines so that the day those inputs exist, scoring them is a function call, and refuse to over-claim in the meantime.

### 2.1 `I2` ensemble calibration

- **Event probability (exact `Decimal`, 60 digits, own normal CDF so every platform agrees):** each model's Normal with its standard deviation inflated by a fixed `spread_inflation = 1.20` (ensembles are under-dispersed; **an a-priori default, not a fit**, because no resolved outcome exists locally). Whole-degree reports use a continuity correction: `>= 55` and `> 54` on whole degrees are the same canonical interval `[54.5, inf)`.
- **Pooling and agreement:** weight-normalised linear opinion pool over `NOAA_GFS`, `NOAA_NBM`, `ECMWF_ENS`, `ECMWF_IFS`; `agreement_spread` (max minus min per-model probability) and `disagreement_sigma` (gap between model means in pooled sigmas); a haircut `min(0.10, 0.05 x disagreement_sigma)` is taken off the side being bought. Forecast clocks must satisfy `run <= available <= decision`, age `<= 12 h` (the recorder's own limit), at least 5 members; duplicates, unknown models, non-positive std and future forecasts fail closed.
- **Empirical member frequencies (what the recorder stores):** Jeffreys smoothing `(p n + 1/2) / (n + 1)` so an ensemble that says 0/82 is not "certain".
- **Sizing:** binary Kelly `f* = (p - c) / (1 - c)`, `c = ask + fee`, **clamped at 0.25x whatever a caller asks for** (`kelly_fraction_clamped` is reported), then clipped to a per-bucket cap ($250), per-market cap ($500, 5 % of bankroll), the shared **daily** cap ($1,500, 15 %, one accumulator for every market decided that day, exactly as the recorder does), and 50 % of displayed depth; shares are whole contracts rounded **down**. A stake above `0.25 x f* x bankroll` is impossible by construction (a property test runs 480 random cases). Minimum edge 0.04, minimum liquidity $50: the recorder's own thresholds, so this engine is never looser than the recorder it re-scores.
- **Two priors the recorder lacks, both explicit:** the model is blended 50/50 with the market's own price (`model_weight_vs_market = 0.5`) because no resolved history shows the ensemble beats the market, and any bucket where the model's side probability exceeds **5x** the market price is **vetoed** as model error or a stale quote until proven otherwise.
- **Mechanics check (synthetic fixture, not weather):** the variance-inflation fitter recovers a known 1.5x spread from 400 simulated resolved events, and the Brier report returns a Brier skill of 0.226 against climatology on 200 of them. Brier, reliability bins, skill versus climatology and versus the market are all implemented, waiting for real outcomes.

### 2.2 Live state scoring, and the provenance discrepancy

`state/weather_markets.json` is re-scored only when it is **fresh** (decision clock within 6 h and not future-dated), its own `snapshot_sha256` and every market's verify, **and** its origin is exactly `live_public`. The file carries no inline `data_origin`; the independent sidecar `state/venue_measurements.json` says `recorders_provenance.i2_weather_markets = "offline_sample"`. The audit text says the recorder's origin "is currently `live_public`". **Those disagree.** The engine fails closed: status `SCORED_BUT_NOT_LIVE_PUBLIC_ORIGIN_UNVERIFIED`, `scored_as_live_edge = false`. An inline origin that conflicts with the sidecar is `PROVENANCE_CONFLICT_FAIL_CLOSED`. The snapshot verifier refuses any document that claims a live edge without all four gates (tested by forging one and re-hashing it).

Measured on the recorded state (6 markets: 4 Polymarket, 2 Kalshi; 56 buckets; 1.87 h old):

| | Recorder | Calibrated engine |
|---|---:|---:|
| Qualifying buckets | 11 | **6** (all 6 were already the recorder's) |
| Dropped / added | | 5 / **0** |
| Vetoed: depth below $50 / model > 5x market | | 2 / 2 |
| Daily stake, one shared cap | $1,499.9954 | **$1,241.52** |
| Model-based expected profit | | $331.20 (an expectation under the blended probability, **not** a realised or measured P&L) |

The recorder already vetoes four Kalshi buckets on books of $2 to $30 (`LIQUIDITY_BELOW_MIN_THRESHOLD`). An unfiltered Kelly sizes them, and this engine's first draft did exactly that and "added" them; the comparison with the recorder exposed it, so the same veto is now enforced here and `added = 0`. The 12-01 New York market carries a roughly 3 to 4 degree gap between the ensemble mean and the centre of the market's prices, and the engine vetoes the two buckets where the model is more than 5x the market.

### 2.3 Cross-venue Polymarket <-> Kalshi net edge and the resolution-divergence guard

- **Fees (exact):** Kalshi `0.07 x contracts x P x (1 - P)` rounded **up to the cent once per order** (`apex.prediction_arb_engine.kalshi_fee_usd`, reused, not re-implemented), Polymarket configured taker bp plus gas (default 0). Per-share Kalshi fee for sizing is rounded up on a 100-contract order (conservative).
- **Capital lock:** annualised simple return `(profit / outlay) x 100 x 365 / days_to_later_resolution`, compared with the **R1** USD opportunity cost from the fresh rate map: the best unlevered lending rate (T-bill benchmark, DeFi lending, yield stable); perp carry and basis never count. On the recorded `state/usd_rate_map.json` that is **6.3312 %** (`kamino_usdc`). With no fresh map the engine uses an explicit **assumed 5 %** and flags `opportunity_cost_assumed`.
- **Resolution-rule divergence guard.** Compared field by field: source authority, station, metric, unit, timezone, day definition, the **canonical event interval**, and the gap between the two resolution clocks. Anything unequal is `<FIELD>_MISMATCH`; anything missing is `RULES_NOT_ATTESTED:<field>` and is **never assumed equal**. Any flag forces `HOLD_RESOLUTION_RISK`. The class `ARB_CANDIDATE_RULES_ATTESTED_MATCH` needs every field attested and equal AND an edge that clears a 150 bp resolution buffer, a 50 bp minimum and 2 % over the opportunity cost. `riskless_claimed` is permanently `false` and the worst case (both legs lose: the whole outlay) is printed beside the best case.
- **Worked example (seeded fixture, exact):** `YES@polymarket 0.40 + NO@kalshi 0.52 = 0.92`; with a $50 basket cap, 53 contracts, Kalshi fee `ceil(0.07 x 53 x 0.52 x 0.48) = $0.93`, outlay $49.69, profit if the rules match $3.31 (666.1 bp), worst case `-$49.69`. Flip one rule (timezone or source authority) and the same numbers classify as `HOLD_RESOLUTION_RISK`.
- **Real recorded markets:** two station-and-date groups exist on both venues (New York and Chicago, 2026-11-30). **0 buckets are the identical event**: Polymarket bands run `55.5 to 57.5`, Kalshi bands run `56.5 to 58.5`, a one-degree offset that is a different event (32 partially overlapping band pairs, none a hedge). The recorder does not carry either venue's resolution source, timezone or day definition, so both groups are `HOLD_RESOLUTION_RISK`. **No venue rule is filled in from memory** (`docs/GROUND_TRUTH.md` section 0): attesting them is a data task, below.

### 2.4 `H16` fast public-source latency scorer

A pure, causal scorer over a merged timeline of official observations and market quotes. It acts only when the **official public record has already decided** the outcome (`RUNNING_MAX_GE`: any received reading at or above the strike decides YES; the window closing below it decides NO; `LATEST_GE`: a released value decides), at probability `0.99 / 0.01` (a revision haircut), against a quote that is still fresh and inside the decision window. Row `i` uses rows `0..i` only; at an identical millisecond a quote sorts **before** an observation (no same-millisecond edge).

- **Hard Line 1 guard (`official_source_guard`):** `source_visibility` must equal `PUBLIC_OFFICIAL` exactly, `is_publicly_verifiable` must be `true`, the feed category must be one of `OFFICIAL_WEATHER_STATION`, `OFFICIAL_SPORTS_FEED`, `OFFICIAL_RESULTS_PAGE`, `OFFICIAL_MACRO_RELEASE`, `OFFICIAL_ONCHAIN_FINALITY` (the same vocabulary as `apex/real_mm_and_speed_holes.py`, pinned by a test), and receipt must not precede publication. A private, unverifiable, unknown-category or acausal observation is counted by reason code and never reaches a decision.
- **Fixture run (labelled `SYNTHETIC_FIXTURE`, no P&L):** the official 60.9 reading arrives at 3 h; the ask takes 10 minutes to reprice from 0.62 to 0.97; the scorer is actionable for 3 rows (lag 0 to 240 s), first net edge `0.35` (`0.99 - (0.62 + 0.02)`), then none once the ask catches up.
- **Real data: none.** No recorded official-feed plus market-book tape exists on this PC, so `real_data.status = NO_LOCAL_TAPE_ENGINE_BUILT_ONLY` and no latency or edge is claimed.

### 2.5 Daily episode log

`build_episode_records` is pure (one record per target date, station, venue and metric, `outcome = null` until a realised value exists). `append_episode_log` is the **only** write path in either module: opt-in, append-only, idempotent per episode key and UTC day, refuses `mainnet` / `testnet` / `.git` paths and a missing parent (it never creates directories), and is never called by the snapshot builder (an AST test pins all three facts).

## 3. Hard Lines 1 to 5 check

| Line | Status |
|---|---|
| Hard Lines 1 to 5 (no spoofing, layering, wash volume, price pushing; no non-public information; no leaked or insider data) | **Clean.** `P14` trades nothing and uses public candles and funding. `P11` `H16` refuses every non-`PUBLIC_OFFICIAL` source by construction, and the cross-venue scorer never treats unattested rules as equal. No order is built, signed or sent; `apex.live.*` is never imported. |
| Kalshi eligibility | **Open, owner-side.** Kalshi needs a US entity (`docs/APEX_MASTER_STRATEGY.md` section on Polymarket / Kalshi). Nothing in this PR contacts either venue. |
| Mainnet | Disarmed and untouched (`state/mainnet/ARMED` absent, 0 of 21 switches). |

## 4. Known weaknesses (flagged once)

- `P14`: daily bars only; survivor bias in the universe; 22 trades; the pair-level Sharpes rest on 0 to 6 trades; the funding sign and the share-based P&L are tested on a seeded spread, not against an exchange; the maker-entry row cannot model queue position or adverse selection.
- `P14`: `data/hl/d1` carries candles for some majors before they listed on Hyperliquid; those bars are masked by the first positive bulk volume day, so the effective start is `2023-06-13` for everything.
- `P11`: calibration defaults are priors, not fits; the market-blend and the 5x veto are conservative design choices that no resolved data has yet tested; the recorder gives bucket probabilities and model means but not per-model standard deviations, so disagreement is measured in the width recovered from the bucket distribution.
- `P11`: the live weather state is labelled `offline_sample` by the independent provenance sidecar. If that label is stale, fixing the sidecar (not this engine) is what unlocks a live-edge claim.
- `P11` cross-venue and `H16` have no real-data backtest at all; the worked examples are seeded fixtures.

## 5. What is needed to move either pillar past "engine built" (data tasks, no approval needed to start)

1. **`P11`:** store every weather market through resolution (the recorder already writes `data/recorders/weather_markets.jsonl`; no history exists yet), plus the realised station value; then `fit_spread_inflation` and `brier_report` give the first real calibration score and Brier skill versus the market.
2. **`P11`:** attest each venue's resolution source, timezone and day definition from the venue's own published rules (`docs/GROUND_TRUTH.md` section 8 rule: check the venue or ask the owner, then write it back), so `compare_resolution_rules` can ever return `RULES_ATTESTED_MATCH` on real markets.
3. **`P11` `H16`:** record the official feed and the venue books on one clock for several weeks; that tape is the only way to measure how long the books actually lag.
4. **`P14`:** nothing more is needed to decide the question on daily bars: it fails. A finer-grained Hyperliquid history inside a development window, or a registered residual book with measured maker queue position, would be a different experiment with its own registration.

## 6. Reproduce

```text
python -m apex.hl_tradable_kalman_statarb --now-ms 1796045590000          # summary + sha, fully offline
python -m apex.hl_tradable_kalman_statarb --now-ms 1796045590000 --full   # whole snapshot
python -m apex.prediction_weather_live_edge --now-ms 1796045590000
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/test_wave40i_p11_p14_engines.py tests/test_live_reachability.py tests/test_lane_guard.py
python -m apex.security_audit --root .
python scripts/check_lane_guard.py --base feat/agent-desk --head HEAD
```

The data lake and state live in the main checkout; `data_dir=None` / `state_dir=None` find them from a worktree through the `.git` pointer, or set `APEX_DATA_DIR` / `APEX_STATE_DIR`. Without them each engine degrades to its engine-and-proof-only form and reports `NO_LOCAL_*`; no number is ever invented.

**Verified at commit time:** see the PR description for the exact test counts, security-audit result and lane-guard verdict.
