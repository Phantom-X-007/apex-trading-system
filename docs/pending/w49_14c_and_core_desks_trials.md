# Pre-Registration Bundle — Wave 49 Core Profit Desks (`V1`, `R1–R3`, `S1–S3`, `G1–G3`, `O1–O4`) & Section `14C` Top-10 Closure

- **Status:** Pre-registered pending owner promotion into `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS` untouched per Lane A governance).
- **Lane & Safety Mode:** Pure Lane A (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `PROHIBITS_PRICE_PUSHING = True`).
- **Date:** `2026-12-02`
- **Authority:** `docs/APEX_MASTER_STRATEGY.md` (§1, §10–§13, §14C, Owner Decisions 2026-11-28) & `docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md`.

---

## 1. Hard Lines & Statistical Governance

1. **Hard Line 1 (Zero Deception / Zero Price-Pushing):** All modules trade strictly WITH or AGAINST public structural/flow/liquidation/oracle dynamics; zero self-matching, zero oracle pushing, zero wash volume.
2. **Pure Signals & Exact Arithmetic:** All monetary, fee, funding, slippage, and risk calculations use exact `decimal.Decimal` (50-digit context, `ROUND_HALF_EVEN`), failing closed on raw `float`, `bool`, `NaN`, `Inf`, negative prices, crossed quotes, stale or future timestamps.
3. **Zero Mid-Fills:** Every taker leg crosses bid/ask + fee + slippage; every post-only maker leg requires bar high/low touch past a queue buffer, applies adverse-selection markout, and forces a taker exit if an exit limit fails to fill.
4. **Mandatory `prefix_sha256` Causality Proof:** Every signal engine ships with a deterministic lookahead-shuffling `prefix_sha256` proof verifying (a) exact prefix invariance through `cut_idx`, (b) non-trivial suffix mutation after `cut_idx`, and (c) detection of a deliberately leaky negative control.
5. **Honest Verdict Labeling:** Only four verdicts are emitted: `REAL_DATA_VERIFIED`, `REAL_DATA_RECORDED_FAILURE`, `AWAITING_EXTERNAL_VENUE_DATA`, and `DATA_UNAVAILABLE`. Synthetic fixtures are never reported as `REAL_DATA_VERIFIED`.

---

## 2. Section `14C` Top-10 Consolidated Trials (`apex/strategies/w49_14c_closure_suite.py`)

| Trial ID | Mechanism & Exact Math | Costs & Constraints | Holdout / Fresh-Data Rule | Pass Bar |
|---|---|---|---|---|
| `w49_buy_the_breakers_inv141` | Exact inverse of HL_EDGE 141 after BTC 1h drop `<= -2.5%`: long worst-third breakers (`+0.50`), short best-third holders (`-0.50`), inverse 30d vol weighted, 12h hold. | HL taker `4.5 bp` + `2/6 bp` slippage per side (2 legs RT) + 12h funding; maker `1.5 bp` sensitivity reported separately. | **ZERO dev peeking:** owner lock lifted 2026-11-28; all bars `<= 2023-12-31` strictly excluded; judged ONLY on unopened holdout `2024-01-01..2026-10-31` + forward events. | `n >= 10`, net taker mean `> 0`, `t > 1.65`, `max_dd < 25%`, `prefix_sha256` pass. |
| `w49_absorb_gate_209_fresh` | Exact-`Decimal` 1st-eigenvalue absorption ratio $\lambda_1 / \mathrm{tr}(\Sigma)$ over trailing window; zeroes short trend leg ONLY when absorption `> trailing Q80` AND trailing market return `< 0`. | Taker turnover fee `4.5 bp`; long trend leg untouched. | Owner lock lifted 2026-11-28; strictly fresh data `>= 2025-01-01`. | Improves net Sharpe or reduces `max_dd` vs ungated trend book on fresh data; `prefix_sha256` pass. |
| `w49_stop_throttle_regime` | `4× ATR(20)` trailing stop + dual regime throttle (`BTC < MA200` -> `0.50×`, `box_spread >= 100 bp` -> `0.50×`, `>= 130 bp` or both -> `0.25×`, else `1.00×`). | Taker `4.5 bp` + `2.0 bp` slippage per rebalance; benchmarked against legacy `10%` fixed stop + flat DD throttle (645/649-day always-on baseline). | Causal rolling ATR(20) and MA(200) only. | Frees book from always-on throttle (`binding < 85%`) with higher net Sharpe / fewer premature stopouts; `prefix_sha256` pass. |
| `w49_vol_premium_deribit` | Half vol target (`5%`), short strangle sold at `bid` + protective OTM wings bought at `ask` (`25%` premium budget cap), gated by calm-uptrend (`BTC > MA200`, `ROC-reset calm`, `box < 100 bp`). | Deribit exact fee `min(0.0003 * underlying, 0.125 * option_px)` per leg; risk reductions never blocked. | Requires real Deribit options archive (`AWAITING_EXTERNAL_VENUE_DATA` until populated). | Net Sharpe `> 0.75`, `max_dd < 15%`, tail DD strictly below unhedged; `prefix_sha256` pass. |
| `w49_maker_only_cost_revival` | Post-only queue-safe maker re-evaluation of `hour_season` (#241, 21–22 UTC), `lead_lag` (C243, BTC 1h shock -> alt), and cost-rejected families from `docs/idea_triage.csv`. | Limit touch past `1.0 bp` queue buffer, `1.5 bp` HL maker fee + `0.5 bp` adverse selection, forced taker exit (`4.5 bp + 2.0 bp`) if exit limit misses. | Strictly pre-bar signal decision. | Positive net maker expectancy after forced exits & adverse markout; `prefix_sha256` pass. |
| `w49_rotation_calm_identity` | Fail-closed spot-market identity guard checking `(universe_index, pair_name, base_token_index, base_token_id, base_token_name, quote_token_name, sz_decimals)` across `spotMeta` snapshots + `> 50%` discontinuity halt. | Blocks new rebalances on mismatch; risk reductions (`HALT`/`FLATTEN`) never blocked. | Deterministic structural guard. | Zero silent spot-pair index/token swaps pass unflagged. |
| `w49_statarb_s20_control` | Causal rolling z-score spread (`|z| >= 2.0` entry, `|z| <= 0.5` exit) with mandatory matched circular-shift controls (`>= 20` draws) on **BOTH** dev and holdout windows. | Two-leg taker + slippage (`13.0 bp` RT). | Fails closed (`MISSING_HOLDOUT_CONTROL`) if holdout controls omitted. | Both dev & holdout beat control `+ 2 SD` and holdout Sharpe `> 0.50`; `prefix_sha256` pass. |
| `w49_holiday_fade_expanded` | Expanded 5-region closure calendar (`US_NYSE`, `HK_HKEX`, `KR_KRX`, `IN_NSE`, `ME_TADAWUL_UAE`) fading closed-session 24/7 perp/CFD drift `>= 0.8%` at cash reopen. | `6.0 bp` RT cost + funding; provisional Islamic-lunar dates explicitly tagged and blocked unless moon-sighting confirmed. | Pre-known published exchange schedules only. | `>= 15` unique closure events/yr, positive net mean `t > 1.65`; `prefix_sha256` pass. |
| `w49_venue_retriage` | Deterministic routing of all 9 `VENUE` families in `docs/idea_triage.csv` (`kimchi_arb_upbit`, `product_yield_hedged`, `stable_peg`, `staked_discount`, `cfd_triple_swap`, `token_migration`, `binance_spot_basis`, `okx_binance_gap`, `delist_basis_binance`). | Explicit desk assignment, unblock owner, and external data blocker per family. | Live repo `docs/idea_triage.csv`. | 100% of VENUE rows deterministically routed with zero unmapped families. |

---

## 3. Core Profit Desks Pre-Registrations (`V1`, `R1–R3`, `S1–S3`, `G1–G3`, `O1–O4`)

1. **`O1` Flash-Loan Liquidator Shadow (`apex/liq_desk/o1_liquidator_shadow.py`):**
   - Covers Solana (`kamino`, `marginfi`, `save`, `drift` — Drift micro-live quarantined pending incident review) and EVM (`aave`, `morpho`, `euler`, `spark`).
   - Net EV = `gross_bonus_usd - flash_loan_fee_usd - swap_cost_usd - gas_and_jito_tip_usd`; risk-adjusted EV weighted by latency-race win probability `P(win) = comp^2 / (our^2 + comp^2)` bounded to `[0.05, 0.95]`.
   - Includes Coupling #14 (`O1 × Meme Desk`) meme-collateral liquidation tagging and O4 manipulation veto.
2. **`O2` HL Liquidation-Cascade Two Registered Trials (`apex/liq_desk/o2_o4_cascade_and_radar.py`, `cascade_and_radar.py`):**
   - Trial 1: `o2_front_run_magnet` (trade WITH momentum into dense public HL liquidation cluster, cover at cluster).
   - Trial 2: `o2_ride_chain` (hold cascade continuation toward next dense cluster after trigger fires; never fades cascades per C244).
   - Control: matched-distance random price levels; vetoed immediately by O4 `APEX_SELF_DEFENCE_NO_HOLD`.
3. **`O3` Pyth/Chainlink Oracle-Lag Analyzer (`apex/liq_desk/o3_oracle_lag_analyzer.py`):**
   - Measures deviation-threshold & heartbeat lag percentiles (`p50/p75/p90/p95/p99`) per `(feed_kind, protocol, asset)`.
   - Executable NO-MID-FILL edge against `cex_bid` (buying from downward-stale oracle) or `cex_ask` (selling into upward-stale oracle) net of protocol fee, CEX hedge taker fee, gas, adverse selection, and Pyth confidence half-width.
   - Per-protocol ToS disclosure flagged once; zero oracle manipulation; O4 veto integrated.
4. **`O4` Mango/JELLY Manipulation Radar (`apex/liq_desk/cascade_and_radar.py`, `o2_o4_cascade_and_radar.py`):**
   - Enforces immediate `APEX_SELF_DEFENCE_NO_HOLD` (`max_allowed_hl_size = 0`) on any attacked HL market while never blocking risk reductions.
5. **`V1` 3-Universe `roc_reset` (`apex/roc_reset.py`):**
   - Extends V1 across all 3 Master Strategy §1 universes: (1) Binance USD-M perps (`crypto`), (2) HL `xyz` stand-ins with explicit Cluster-80 declaration & spell-matched control (`etf`), and (3) IC Markets MT5 demo terminal daily history (`mt5`, demo-only / live MT5 strictly read-only, broker spread+commission + swap/triple-Wednesday rollover), plus correlation checks vs `ma50_trend` & `bayes_band` and canonical zero-float `content_sha256` snapshot sealing.
6. **`R1–R3` Rate Desk (`apex/rates/usd_rate_map.py`):**
   - European-only linear USD/USDC box spreads (SPX + Deribit), Aave/Morpho/Kamino, sUSDe/T-Bill, HL/Binance/Bybit/OKX funding & basis; R2 4-leg cost-modeled rate arb; R3 financing (`<= 50%` equity cap, `< 2%` spread auto-cut, `>= 100 bp` / `>= 130 bp` box-stress global deleveraging gate); canonical `content_sha256` & `snapshot_sha256` sealing.
7. **`S1–S3` Session Desk (`apex/sessions/session_desk.py`) & `G1–G3` Ground-Truth Desk (`apex/ground_truth/`):**
   - `S1–S3` emits zero-float canonically sealed `content_sha256` snapshots (`build_session_desk_sealed_snapshot` / `verify_session_desk_snapshot`).
   - `G1` supports Landsat-8/9 + ECOSTRESS + Sentinel-2 STAC parsing across the 24-site AI data-center registry; `G2` 5-stream on-chain thermal camera; `G3` PJM/ERCOT/EIA interconnection queues; all emit canonically sealed `content_sha256` & `snapshot_sha256` snapshots.
8. **Public Historical Archive Fetcher (`apex/data/public_archive_fetcher.py`):**
   - Zero-key HTTPS allowlisted fetcher for Bybit, OKX, Deribit, NOAA, and Planetary Computer STAC with disabled redirects, `[1s, 30s]` timeout bounds, `25 MiB` cap, atomic JSON writes into `data/`, and deterministic `AWAITING_EXTERNAL_VENUE_DATA` offline fallback.
