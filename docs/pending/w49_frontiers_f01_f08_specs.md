# Wave 49-S5 Specification & Real-Lake Audit: Missed Frontiers `F01–F08`, Center Book Internal Crossing (`P13`), and Real-Lake Batch Certifier

- **Status:** `DRAFT PROPOSAL — PURE LANE A — PAPER_SHADOW_ONLY` (not a registration in `docs/HL_EDGE.md`; `apex/trials.py` `REGISTRY_TRIALS = 320` unchanged).
- **Lane & Scope:** Pure Lane A (`LIVE_ORDER_CAPABLE = False`, `PAPER_SHADOW_ONLY = True`, zero edits to any Lane B file, zero `apex.live` imports).
- **Predecessor Continuity:** Builds non-destructively alongside Wave 40-B (`apex/missed_frontiers_f01_f08_engine.py`, untouched so Wave 40-B tests remain 100% green) by introducing a modular production-grade `apex/frontiers/` package, zero-copy DuckDB `data/depth` + `data/m1` mining in `apex/data_catalog.py`, Center Book `P13` + BOCPD/Conformal risk scaling in `apex/fund/portfolio_router.py` and `apex/fund/multi_exec_orchestrator.py`, and exact-`Decimal` batch certification across `F01–F08` & `P01–P16` in `apex/fund/benchmark_certifier.py` and `apex/replay_harness.py`.
- **Hard Lines 1–5 & Three-Plane Isolation:**
  - Hard Line 1: Strictly clean edges only — `F08` aligns directly with `deploy/ofa_intent_solver_router.mjs` (`CLEAN_OFA_STRATEGIES`, toxic regex denylist, `DRIFT_PROGRAM_ID` hard-block, `MAX_COW_SOLVER_SURPLUS_SHARE_BPS = 5000`).
  - Hard Lines 2–5: Zero custody of customer funds, zero reading of Intafaced individual customer orders, zero mid-fill or lookahead cheating, fail-closed on stale/corrupt/future-dated/NaN/Inf telemetry, risk reductions (`reduce_only`, `HALT`, `FLATTEN`) are never blocked or scaled down.
  - Honest Verdict Policy: Every frontier and batch spec carries one of three explicit honest statuses — `REAL_DATA_VERIFIED`, `REAL_DATA_RECORDED_FAILURE`, or `AWAITING_EXTERNAL_VENUE_DATA` (plus `SYNTHETIC_FIXTURE_PLUMBING_ONLY` / `FAIL_CAUSALITY_LEAK` in the batch certifier). Offline CI fixtures can **never** emit `REAL_DATA_VERIFIED`.

---

## 1. Module Architecture (Pure Lane A)

| Module | Role | Key Invariants |
|---|---|---|
| `apex/frontiers/common.py` | Shared exact `Decimal` math, Black-Scholes Greeks, canonical zero-float JSON, `content_sha256` sealing/verification, viewer-safety guard, `prove_prefix_causality` (`prefix_sha256` + leaky negative control + vacuous-signal check) | Rejects `float`, `NaN`, `Inf`, `bool`, raw `0x` addresses, external URLs, OS paths, and vacuous signals |
| `apex/frontiers/f01_portfolio_margin.py` | Cross-venue portfolio-margin haircut & margin-table matrix (`OKX_PM`, `BYBIT_UTA`, `DERIBIT_PM`, `HYPERLIQUID_UNIFIED`), liquidation-distance optimizer, cross-venue unnettable control, real funding-panel study | Proves cross-venue legs cannot net (`pm_lift_multiplier == 1`); enforces hard min liquidation-distance floor |
| `apex/frontiers/f02_microstructure_l2.py` | Zero-copy DuckDB mining of `data/depth` & `data/m1` (`<= 2026-08-31`), L2 microprice skew, realistic queue-position maker fill simulator (no mid-fills, HL `<=40ms` cancel-priority credit), 1m & 5m causal signals | Graceful CI fixture fallback when `data/` is absent; never assumes mid-price fills |
| `apex/frontiers/f03_kimchi_arb.py` | Upbit & Bithumb dual-venue Kimchi premium scorer, exact FX/wire/transit/remittance-cap ROC model, fail-closed rail-readiness compliance flags, live `state/stable_depeg_kimchi_live.json` reader | `lawful_rail_ready` defaults to `False` (`BLOCKED_NO_LAWFUL_KRW_RAIL`) until legal/banking gates pass |
| `apex/frontiers/f04_cme_weekend_gap.py` | DST-exact CME Friday close / Sunday 22:00 UTC open windows, Monday basis convergence model, real hourly BTC/ETH + funding study (`<= 2026-08-31`), `weekend_fade` de-correlation proof | Computes exact Pearson correlation, orthogonal variance `1 - rho^2`, and tail-loss overlap vs `weekend_fade` |
| `apex/frontiers/f05_pendle_yield_rotator.py` | Exact `Decimal` PT pull-to-par maturity convergence, `PT + YT = 1` SY parity YT implied-vs-realized arb, sUSDe/HLP/Aave/T-Bill collateral stacking auto-rotator (`P10`), live `state/defi_yields_pendle_live.json` parser | Refuses stablecoin depeg (`< 0.995`), enforces T-Bill floor + protocol caps + switch-cost hysteresis |
| `apex/frontiers/f06_launchpool_premarket.py` | `HL_HYPERP`, `BINANCE_LAUNCHPOOL`, `BYBIT_PREMARKET` convergence models, post-TGE unlock/dilution decay scorer, real `101`-coin / `372`-event unlock study (`<= 2024-12-31`) with 37-day shifted placebo control | Rejects edge whenever shifted placebo equals or beats the real event window |
| `apex/frontiers/f07_options_skew_gex.py` | 25-delta RR25/BF25 Deribit vs IBIT cross-venue skew surface, vega-neutral calendar spread, gamma-scalping dispersion breakeven, H12 dealer GEX magnet pinning & zero-gamma flip, live Deribit + real `data/binance_bvol` (`<= 2025-06-30`) evaluation | Exact `Decimal` per-strike Black-Scholes gamma GEX; refuses duplicate strikes |
| `apex/frontiers/f08_bridge_intent_solver.py` | Hard Line 1 clean-intent guard aligned with `deploy/ofa_intent_solver_router.mjs`, Across/Stargate/CoW/UniswapX net-spread & fill-rate solver model, exact 2-way CoW uniform clearing (`<= 5000` bps cap), deterministic inventory-capped planner | Hard-blocks sandwich/frontrun/toxic classes and `DRIFT_PROGRAM_ID` (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`) |
| `apex/frontiers/suite.py` | `build_frontiers_v2_suite_snapshot`, `verify_frontiers_v2_suite_snapshot`, `generate_frontier_sleeve_intents` (`frontier_f01`..`frontier_f08`) | Verifies all 8 child envelopes + suite `content_sha256` + viewer safety |
| `apex/data_catalog.py` | Read-only worktree-aware `discover_local_data_dir` / `discover_local_state_dir` and zero-copy lazy-DuckDB `query_parquet_duckdb` / `mine_depth_and_m1_duckdb` | Refuses `mainnet`/`testnet`/`.git`; enforces sealed holdout `end_utc` cutoffs |
| `apex/fund/portfolio_router.py` & `apex/fund/multi_exec_orchestrator.py` | Center Book Internal Crossing (`P13`) uniting standard sleeves + `frontier_f01`..`frontier_f08`, `BocpdConformalRiskScale` fail-closed scaling, expanded `assert_three_plane_isolation` | Exact `Decimal` quantity/notional conservation; `reduce_only` reductions 100% immune; zero Intafaced customer keys |
| `apex/fund/benchmark_certifier.py` & `apex/replay_harness.py` | Pure-stdlib exact `Decimal` DSR, CSCV PBO, purged walk-forward with embargo, `certify_batch_candidates`, `verify_batch_certification_report`, and 24-spec `run_real_lake_batch_certification` (`F01–F08` + `P01–P16`) | Lazy `duckdb` import; strict anti-synthetic-mislabeling invariant; preserves pure-stdlib AST whitelist |

---

## 2. Frontier-by-Frontier Mathematical Specifications & Measured Results

All real-lake runs below strictly honor sealed holdout cutoffs (`2024-12-31` for funding/unlocks, `2025-06-30` for BVOL, `2026-08-31 23:59:59` for m1/depth/hourly). Every frontier passes causal lookahead shuffling (`prefix_sha256` match across multiple cuts + leaky negative control caught + non-vacuous signal).

### `F01` — Portfolio-Margin Cross-Venue Capital Efficiency & Liquidation-Distance Optimizer
- **Math Spec:**
  - Effective collateral value per asset $a$ on venue $v$: $C_{\text{eff}}(v,a) = C_{\text{raw}} \cdot (1 - h_{v,a})$ where $h_{v,a}$ is the exact `Decimal` venue haircut (`OKX_PM`, `BYBIT_UTA`, `DERIBIT_PM`, `HYPERLIQUID_UNIFIED`).
  - Under same-venue delta-hedged portfolio margin (spot long + perp short), initial margin collapses from $IM_{\text{iso}} = IM_{\text{spot}} + IM_{\text{perp}}$ to $IM_{\text{PM}} = IM_{\text{iso}} \cdot (1 - \rho_{\text{offset}}(v))$, whereas across two distinct venues (`cross_venue_unnettable_pair`) netting is physically impossible (`pm_lift_multiplier = 1`).
  - Liquidation distance on venue $v$: $d_{\text{liq}} = \max\left(0, \frac{E_{\text{eff}} - MM}{N_{\text{gross}}}\right)$. The allocator maximizes net carry USD/yr subject to per-venue concentration cap and hard floor $d_{\text{liq}} \ge d_{\min}$ (`25.0%` default).
- **Reference Model Verification:**
  - Same-venue PM vs Isolated (`$100,000` capital, `d_min = 25%`): PM achieves `9.3500%` ROC (`$9,350.00/yr`, min liq distance `64.0000%`) vs Isolated `7.5197%` ROC (`$7,519.68/yr`, min liq distance `25.0000%`) — an exact `+183.03 bp/yr` structural margin lift.
  - Cross-venue unnettable check: `pm_lift_multiplier = 1` (zero fake cross-venue offset).
- **Real-Lake Study (`data/funding`, 18 coins, `2020-01-01`..`2024-12-31`):**
  - Causal multi-coin cross-sectional funding selection vs equal-weight control (net of `15.5 bp` turnover): OOS uplift `-2.646 bp/day`, `passed_dev_bar = False`.
  - Live `state/usd_rate_map.json` parser verified (`FRESH` at live clock; `FUTURE_DATED_FAIL_CLOSED` under past deterministic clock).
- **Honest Status:** Real-lake `REAL_DATA_RECORDED_FAILURE` (CI offline: `AWAITING_EXTERNAL_VENUE_DATA`).

### `F02` — Intraday 1m/5m L2 Orderbook Microstructure & Funding-Reset-Hour Micro-Edge
- **Math Spec:**
  - Microprice from top-of-book $(b, q_b, a, q_a)$: $P_{\mu} = \frac{b \cdot q_a + a \cdot q_b}{q_b + q_a}$, skew $\Delta_{\mu} = 10^4 \cdot \frac{P_{\mu} - m}{m}$ bp.
  - Maker queue-position fill simulator (`simulate_maker_queue_fill`, zero mid-fills): buy limit at $L$ fills only if bar low touches or trades through $L$ AND traded volume depletes `queue_ahead_usd`; price-through bars incur adverse-selection penalty unless `hl_cancel_latency_ms <= 40` triggers cancel-priority credit.
  - Zero-copy DuckDB SQL mining over `data/m1/*.parquet` and `data/depth/*.parquet` computes reset-hour (`reset_minus1m`, `reset_0m`, `reset_plus1m`) vs `control_0m` and `baseline` profiles plus 5-minute `time_bucket` rollups strictly `<= 2026-08-31 23:59:59`.
- **Real-Lake Study (DuckDB zero-copy on `BTC` & `ETH`):**
  - Mined `1,390,872` baseline 1m bars + `2,922` `reset_0m` bars + `268` depth rows per coin.
  - Real microstructure regime confirmed: BTC `reset_0m` median quote volume `$10,829,214.50` vs baseline `$5,361,652.75` (`2.02x`), mean imbalance `+0.028585` vs `-0.006937`; ETH `reset_0m` `$6,474,449.75` vs `$3,793,380.88` (`1.71x`).
  - Realistic queue-position maker backtest: 1m OOS Sharpe `-10.0381` (`-8.4243 bp/period`, `2x` cost `-20.1068`), 5m full Sharpe `-8.0543` (`-9.9982 bp/period`, `DSR = 0`), `passed_dev_bar = False`.
- **Honest Status:** Real-lake `REAL_DATA_RECORDED_FAILURE` (CI offline: `AWAITING_EXTERNAL_VENUE_DATA`).

### `F03` — KRW/USD Regulated Kimchi Premium Arbitrage (Upbit & Bithumb)
- **Math Spec:**
  - For Korean venue $k \in \{\text{Upbit}, \text{Bithumb}\}$ with KRW quote $P_k^{\text{KRW}}$, spot FX $FX_{\text{KRW/USD}}$, and global perp mark $P_{\text{perp}}^{\text{USD}}$:
    $$\text{prem}_k = 10^4 \cdot \left(\frac{P_k^{\text{KRW}} / FX_{\text{KRW/USD}}}{P_{\text{perp}}^{\text{USD}}} - 1\right) \text{ bp}.$$
  - Exact net cycle edge deducts onshore taker fee, global perp fee, FX spread, bank wire + crypto withdrawal fees, transit/dwell funding drag, and caps annual turnover by statutory FX remittance limit.
  - `evaluate_rail_readiness` fails closed (`lawful_rail_ready = False`, `BLOCKED_NO_LAWFUL_KRW_RAIL`) unless all compliance flags (entity license, bank FX approval, VASP travel rule, counterparty whitelist, counsel sign-off) are explicitly `True`.
- **Live Telemetry Check (`state/stable_depeg_kimchi_live.json`):**
  - Live clock parse `FRESH_LIVE_PUBLIC` (`sample_count = 12`, `last_premium_bp = -3.6623`, `age_hours = 11.65`); deterministic past clock fails closed (`STALE_FAIL_CLOSED`). No multi-year aligned Upbit/Bithumb + KRW/USD FX history on disk.
- **Honest Status:** `AWAITING_EXTERNAL_VENUE_DATA` (both real-lake and CI).

### `F04` — CME-to-Crypto Perp Weekend Gap & Monday Basis Convergence
- **Math Spec:**
  - DST-exact US Eastern CME session window: Friday 16:00 CT (`21:00 UTC` EDT / `22:00 UTC` EST) close to Sunday 17:00 CT (`22:00 UTC` EDT / `23:00 UTC` EST) reopen.
  - Excess Monday basis vs carry-rate fair basis: $b_{\text{ex}} = b_{\text{obs}} - b_{\text{fair}}$ where $b_{\text{fair}} = r_{\text{annual}} \cdot \frac{\text{DTE}}{365} \cdot 10^4$ bp. Expected convergence over horizon $\tau$ with half-life $h$: $\Delta b = b_{\text{ex}} \cdot (1 - 2^{-\tau/h})$, net of perp funding impact and round-trip execution cost.
  - Explicit de-correlation proof against `weekend_fade`: exact Pearson $\rho$, orthogonal variance share $1 - \rho^2$, and joint tail-loss overlap rate.
- **Real-Lake Study (`BTCUSDT_H1.csv` / `ETHUSDT_H1.csv`, 347 weekends, `<= 2026-08-31`):**
  - Full sample: Sharpe `-0.9975` (`t = -2.577`, `-20.6868 bp/wk`, `DSR = 0`).
  - OOS 2023+ (`n = 192`): Sharpe `-0.3974` (`-7.1073 bp/wk`), `2x` cost Sharpe `-0.4741` (`-8.5292 bp/wk`).
  - De-correlation vs `weekend_fade`: `pearson_corr = 0.1582`, `orthogonal_variance_share = 0.9750`, `tail_loss_overlap_rate = 0.1718` (`decorrelated_pass = True`).
- **Honest Status:** Real-lake `REAL_DATA_RECORDED_FAILURE` (CI offline: `AWAITING_EXTERNAL_VENUE_DATA`).

### `F05` — Pendle PT/YT Fixed-Rate & Implied-Yield Auto-Rotator (`P10`)
- **Math Spec:**
  - Exact SY parity: $P_{\text{PT}} + P_{\text{YT}} = 1$. Refuses any market where underlying stablecoin peg $< 0.995$.
  - PT implied fixed APY: $\text{APY}_{\text{imp}} = (P_{\text{PT}}^{-365/\text{DTE}} - 1) \cdot 100\%$, net of annualized gas, AMM slippage, and depeg haircut.
  - YT implied-vs-realized arbitrage: YT leverage $L_{\text{YT}} = 1 / P_{\text{YT}}$; action is `LONG_YT_FLOATING_CHEAP` or `LONG_PT_FIXED_RICH` only when $|\text{APY}_{\text{real}} - \text{APY}_{\text{imp}}|$ exceeds cost drag + hysteresis buffer.
  - Collateral stacking router (`route_collateral_stack`) optimizes net APY across T-Bill, Aave, sUSDe, HLP, and Pendle PT slots under a hard T-Bill liquidity floor, per-protocol caps, depeg exclusion, and switch-cost hysteresis (`HOLD_EXISTING_SLOT` when extra yield over horizon $\le$ switch cost).
- **Live Telemetry Check (`state/defi_yields_pendle_live.json`):**
  - Live clock parse `FRESH_LIVE_PUBLIC`: `12` eligible live Pendle markets parsed (`SUSDX`, `REUSD`, `USD3`, `SIUSD`, `SUSDFR`, etc.) + `hlp_apr_pct = 11.0718%`. No historical daily Pendle PT/YT time series on disk for multi-year walk-forward certification.
- **Honest Status:** `AWAITING_EXTERNAL_VENUE_DATA` (both real-lake and CI).

### `F06` — CEX Launchpool / Pre-Market Perp-to-Spot Convergence & Listing Decay
- **Math Spec:**
  - Venue-specific convergence models for `HL_HYPERP` (hyperp index cap / spot convergence), `BINANCE_LAUNCHPOOL` (farming yield & claim sell pressure), and `BYBIT_PREMARKET` (pre-market OTC collateralized delivery spread).
  - Post-TGE decay pressure score combines float-to-FDV ratio, initial airdrop/farming sell overhang, and pre-market premium into a `[0, 100]` composite (`HIGH_DECAY_SHORT_CANDIDATE` when `>= 65`).
- **Real-Lake Study (`data/universe_ohlcv` + unlock schedules, `101` coins / `372` events, `<= 2024-12-31`):**
  - Event window mean net `+61.46 bp`, `oos_2x_cost = +15.44 bp`, **but** 37-day shifted placebo control returned `+117.19 bp` (placebo outperformed real event -> fails placebo dominance, `passed_dev_bar = False`).
- **Honest Status:** Real-lake `REAL_DATA_RECORDED_FAILURE` (CI offline: `AWAITING_EXTERNAL_VENUE_DATA`).

### `F07` — Deribit & IBIT Options Skew, Calendar Spread, Gamma-Scalping Dispersion & Dealer GEX Pinning (`H12`)
- **Math Spec:**
  - 25-delta surface metrics on Deribit and IBIT: $\text{RR25} = \sigma_{25c} - \sigma_{25p}$, $\text{BF25} = \frac{\sigma_{25c} + \sigma_{25p}}{2} - \sigma_{\text{ATM}}$, cross-venue ATM and RR25 spread signals.
  - Vega-neutral calendar spread ratio: $r_{\text{front/back}} = \nu_{\text{back}} / \nu_{\text{front}}$ via exact `Decimal` Black-Scholes Greeks (`bs_greeks_decimal`).
  - Gamma-scalping dispersion daily breakeven move: $\Delta S / S = \sqrt{\frac{2 |\Theta_{\text{daily}}|}{\Gamma \cdot S^2}}$ net of daily delta-rehedge transaction cost.
  - `H12` dealer GEX pinning: per-strike net gamma exposure $\text{GEX}_K = \text{dealer\_sign} \cdot \Gamma_K \cdot \text{OI}_K \cdot S^2 \cdot 0.01$; detects positive-GEX magnet strike (`TRADE_TOWARD_MAGNET_PIN`) vs negative-GEX acceleration regime (`GAMMA_BREAKOUT_CAUTION_NO_FADE`) and computes piecewise-linear zero-gamma flip strike.
- **Real-Lake & Live Telemetry Study:**
  - Live `state/deribit_options_live.json` parsed (`FRESH_LIVE_PUBLIC` at live clock: BTC `910` instruments @ `$61,235.60`, ETH `722` instruments @ `$1,711.30`).
  - Real `data/binance_bvol` (`<= 2025-06-30`, sealed from `2025-07-01`): wing-hedged condor full Sharpe `-1.1116` (`n = 735`, `-0.5325 bp/period`, `DSR = 0`), OOS Sharpe `-1.6935` (`n = 365`), `2x` cost OOS Sharpe `-4.8290`, `passed_dev_bar = False`.
- **Honest Status:** Real-lake `REAL_DATA_RECORDED_FAILURE` (CI offline: `AWAITING_EXTERNAL_VENUE_DATA`).

### `F08` — L2 Bridge Liquidity-Imbalance & Intent-Solver Fill Capture (Across / Stargate / CoW / UniswapX)
- **Math Spec:**
  - Hard Line 1 clean-intent verifier (`enforce_hard_line_1_clean_intent`) mirrors `deploy/ofa_intent_solver_router.mjs`: only `CLEAN_OFA_STRATEGIES` permitted; toxic regexes (`sandwich`, `frontrun`, `backrun_victim`, `jit_extract`, `liquidation_snipe`, `drift_exploit`) rejected; `DRIFT_PROGRAM_ID` (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`) and any `drift*` identifier hard-blocked; CoW solver surplus share capped at `<= 5000` bps.
  - Quadratic bridge imbalance fee curve: $f(u) = f_{\text{base}} + k \cdot (1 - u)^2$ bp (at $u \in \{1.0, 0.8, 0.6, 0.4\}$: `4.0`, `6.4`, `13.6`, `25.6` bp).
  - Exact 2-way CoW uniform clearing (`match_cow_two_way_exact`): zero AMM fee paid, uniform clearing price maximizing shared surplus, solver share bounded by `MAX_COW_SOLVER_SURPLUS_SHARE_BPS`.
  - Multi-venue solver EV model (`Across`, `Stargate`, `CoW`, `UniswapX`): deducts gas, L1 data fee, relayer/rebalance drag, and fixed daily solver infra (`$40.00/day`); scenario expected net EV minus fixed infra is `-$30.32/day` (honest negative net EV at scenario volume without historical auction fill logs).
- **Honest Status:** `AWAITING_EXTERNAL_VENUE_DATA` (no historical auction fill/competition dataset on disk).

---

## 3. Center Book Internal Crossing (`P13`), BOCPD/Conformal Scaling & Three-Plane Isolation

Implemented in `apex/fund/portfolio_router.py` and `apex/fund/multi_exec_orchestrator.py`:

1. **Unified Sleeve Registry:** `ALL_CENTER_BOOK_SLEEVES` unites the 5 core sleeves (`prop_mm`, `cross_venue_arb`, `hip3_arb`, `hedge_fund_core`, `mev_evm`) with all 8 frontier sleeves (`frontier_f01`..`frontier_f08`).
2. **BOCPD / Conformal Risk Scaling (`BocpdConformalRiskScale`):**
   - Scales **opening** (`reduce_only=False`) intent quantities by `size_multiplier` (capped further to `<= 0.25` under `CHANGEPOINT_TRIGGER` / `changepoint_prob >= 0.70`) when `regime_state` is in `BOCPD_VALID_REGIMES` and telemetry is fresh (`-60_000 <= now_ms - as_of_ms <= max_age_ms`).
   - **Fail-Closed Default:** Stale (`now_ms - as_of_ms > max_age_ms`), future-dated (`< -60_000`), invalid regime, or non-finite/out-of-range BOCPD telemetry automatically forces defensive `0.15x` scaling (`BOCPD_DEFENSIVE_SCALE`) on openings.
   - **Risk-Reduction Immunity (Hard Line):** Intents with `reduce_only=True` are **100% immune** (`applied_multiplier = 1.0`, `trimmed_qty = 0`), even under stale/malformed/shock BOCPD states.
3. **Zero-Fee Internal Crossing Conservation:**
   - Opposing intents sharing `(venue, symbol)` cross internally at `mid_px` (`0 bp` external venue fee), preserving exact `Decimal` invariants:
     - `original_qty == scaled_qty + trimmed_qty`
     - `accepted_qty == crossed_qty + external_routed_qty`
     - `gross_requested_qty == 2 * crossed_qty + net_external_qty` (on nettable sides)
   - Sealed with canonical `center_book_sha256` (zero floats).
4. **Mechanical Three-Plane Isolation (`assert_three_plane_isolation`):**
   - Recursively inspects payloads, intent metadata, and BOCPD scale inputs, raising `ThreePlaneIsolationError` (without echoing secret values) on any Intafaced Plane 1/2 customer account, customer order, customer fund, deposit/withdrawal, custodial, builder-fee customer, or secret/private-key field.

---

## 4. Real-Lake Batch Certification (`F01–F08` & `P01–P16`)

Implemented in `apex/fund/benchmark_certifier.py` (strictly preserving the pure-stdlib AST whitelist) and `apex/replay_harness.py` (strictly keeping `duckdb` lazy-imported):

- **Exact `Decimal` Statistical Gates:**
  - `compute_decimal_dsr`: Deflated Sharpe Ratio adjusting for skewness, excess kurtosis, sample length, and `REGISTRY_TRIALS = 320`.
  - `compute_decimal_cscv_pbo`: Combinatorially Symmetric Cross-Validation Probability of Backtest Overfitting across $S$ equal time blocks using exact pure-Python combinations.
  - `compute_decimal_purged_walk_forward`: Expanding/rolling OOS folds with explicit purge + embargo gap bars between train and test windows.
- **Anti-Synthetic-Mislabeling Invariant:**
  - Any candidate with `data_origin == CI_SYNTHETIC_FIXTURE` is structurally constrained to `verdict == SYNTHETIC_FIXTURE_PLUMBING_ONLY` and `real_data_certified = False` regardless of Sharpe/DSR/PBO.
  - `verify_batch_certification_report` rejects any report where `verdict == REAL_DATA_VERIFIED` while `data_origin != REAL_LOCAL_LAKE` or `causality_passed is not True`.
- **Funding Mirage Prevention:**
  - Funding specs (`F01`, `P03`) evaluate multi-coin cross-sectional funding selection excess returns vs an equal-weight control net of `15.5 bp` turnover (`_load_real_funding_excess_matrix`, `<= 2024-12-31`), eliminating the zero-basis-risk cumulative-funding mirage.

### Verbatim 24-Spec Batch Results (Measured on Local Lake vs Offline CI)

- **Offline CI Mode (`data/` absent):** `24/24` `SYNTHETIC_FIXTURE_PLUMBING_ONLY`, `24/24` `causality_passed = True`, `0` `REAL_DATA_VERIFIED`.
- **Local Real-Lake Mode (`data/` present, sealed cutoffs enforced):** `24/24` `causality_passed = True`, `0` `REAL_DATA_VERIFIED`, `13` `REAL_DATA_RECORDED_FAILURE`, `11` `AWAITING_EXTERNAL_VENUE_DATA`:

| Spec | Kind | Data Origin | Verdict | Causal | Ann SR | DSR (`N=320`) | Purged WF OOS SR | CSCV PBO |
|---|---|---|---|---|---:|---:|---:|---:|
| `F01` | FRONTIER | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-2.9803` | `0` | `-6.0671` | `0` |
| `F02` | FRONTIER | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-2.6370` | `0.000027` | `-6.7317` | `0.142857` |
| `F03` | FRONTIER | `AWAITING_EXTERNAL_VENUE_DATA` | `AWAITING_EXTERNAL_VENUE_DATA` | PASS | `NA` | `NA` | `NA` | `NA` |
| `F04` | FRONTIER | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-0.3241` | `0.000100` | `-0.5191` | `0.071429` |
| `F05` | FRONTIER | `AWAITING_EXTERNAL_VENUE_DATA` | `AWAITING_EXTERNAL_VENUE_DATA` | PASS | `NA` | `NA` | `NA` | `NA` |
| `F06` | FRONTIER | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-0.3177` | `0.000274` | `0.0255` | `0.514286` |
| `F07` | FRONTIER | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-2.1824` | `0` | `-2.3275` | `0.914286` |
| `F08` | FRONTIER | `AWAITING_EXTERNAL_VENUE_DATA` | `AWAITING_EXTERNAL_VENUE_DATA` | PASS | `NA` | `NA` | `NA` | `NA` |
| `P01` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-0.3241` | `0.000100` | `-0.5191` | `0.071429` |
| `P02` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-2.6370` | `0.000027` | `-6.7317` | `0.142857` |
| `P03` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-2.9803` | `0` | `-6.0671` | `0` |
| `P04` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-2.1824` | `0` | `-2.3275` | `0.914286` |
| `P05` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-0.3177` | `0.000274` | `0.0255` | `0.514286` |
| `P06` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-0.4289` | `0.000202` | `-1.2211` | `0.485714` |
| `P07` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-6.1813` | `0` | `-7.4152` | `0.457143` |
| `P08`–`P13`, `P15`–`P16` | PILLAR | `AWAITING_EXTERNAL_VENUE_DATA` | `AWAITING_EXTERNAL_VENUE_DATA` | PASS | `NA` | `NA` | `NA` | `NA` |
| `P14` | PILLAR | `REAL_LOCAL_LAKE` | `REAL_DATA_RECORDED_FAILURE` | PASS | `-0.3177` | `0.000274` | `0.0255` | `0.514286` |

---

## 5. External Venue Data Prerequisites (Before Any Promotion Candidate)

No frontier or pillar in this wave is promoted to live execution. Future promotion review requires:
1. **`F03`:** Multi-year aligned Upbit/Bithumb KRW orderbook + KRW/USD FX tape AND owner + legal counsel sign-off on licensed KRW/FX banking rails.
2. **`F05`:** Multi-year daily Pendle PT/YT AMM liquidity, implied APY, and realized yield history alongside sUSDe/HLP/Aave collateral haircut history.
3. **`F07`:** Full historical Deribit + IBIT multi-strike options surface & OI tape (beyond BVOL index) to validate 25d skew, calendar, and `H12` GEX pinning OOS.
4. **`F08`:** Historical Across / Stargate / CoW / UniswapX auction fill-rate, solver competition, and L1/L2 gas logs to test net EV above fixed infrastructure costs.
5. **Governance:** Separate owner-approved Lane B PR if any signal later earns `REAL_DATA_VERIFIED` across the full 10-pillar rubric (`apex/fund/benchmark_certifier.py`) and is explicitly approved for registration in `docs/HL_EDGE.md` and `apex/trials.py`.
