# Pre-Registration Bundle — Wave 49 / Squad S4 (Wave 2B, Pure Lane A)

**Scope:** Meme Desk (`M1–M10`) + Standalone `meme_recorder.py` & `deployer_graph.py` + Meme Shield Calibration, Complete Detective File (`H1–H16`), Weather Markets (`I2`) + `TWAP-Follow` & `Depeg-With-Redemption` (closing Gaps G1–G5), and All 15 Cross-Desk Couplings (`C01–C15`) gated on solo verdicts.

- **Status:** Pre-registration draft (`docs/pending/`). `docs/HL_EDGE.md`, `apex/trials.py` (`REGISTRY_TRIALS = 320`), and `docs/pending/alpha_genesis_wave31_discoveries.md` are **UNTOUCHED**.
- **Safety & Lane Invariants:** Pure Lane A (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `MEME_DESK_LIVE_ARMED = False`). Zero `apex.live` imports, zero signing/key imports, zero network I/O in offline tests, Drift protocol hard-blocked across every route, risk reductions (`HALT`, `FLATTEN`, `REDUCE_ONLY`, `COVER_INTO_DUMP`, post-entry Shield/depeg exits, vetoes) never blocked.
- **Hard Line 1 Compliance:** Strictly on the legal trading side. Zero creator-side wash-trading, hidden launch-bundling, coordinated dumps, frontrun/sandwich, non-public leak trading, or oracle price-pushing tooling.

---

## 1. Meme Desk (`M1–M10`), `meme_recorder.py`, `deployer_graph.py` & `meme_shield.py`

### 1.1 Modules & Data Contracts
| Module | Role | Key Invariants |
|---|---|---|
| `apex/meme_desk/meme_recorder.py` | Append-only multi-launchpad (`pump.fun`, `letsbonk`/`bonk.fun`, `Zora`, `Clanker`, `four.meme`) mint + first-120s tape recorder | Canonical `DATA_CONTRACT`, `FIRST_120S_WINDOW_MS = 120_000`, point-in-time `Stamp(slot, ms, index)` vs `seen` receipt watermark, SHA-256 hash-chained JSONL (`prev_row_sha256 -> row_sha256`), zero raw floats, fail-closed on torn/duplicate/future rows. |
| `apex/meme_desk/deployer_graph.py` | Cross-chain 3-hop funding-graph cluster & factory-network reputation DB | Seeded with V2 43-wallet factory network (`1,727` coins in 59d, `3 s` median dump, `$1.06M` USDC / 188 in / 0 out), V4 `$KIMCHI` (`79%` self-buy, `75%` 57s handoff, `$21.5M/$1.3M` liq), and V3 `$LIBRA` insider bundle cluster. Expands dynamically via point-in-time `GraphFundingEdge`, `CrossChainBridgeLink`, and `DeployerLaunchRecord` (`>= 20` launches/30d). |
| `apex/meme_shield.py` | `< 50 ms` instant gatekeeper + post-entry continuous exit triggers + exact `Decimal` bonding-curve cost model | Instant checks (deployer history, funding parent, dev buy size, authorities, metadata) under `50 ms` SLA (`evaluate_fast_gate_timed`, Rust kernel parity preserved). Continuous triggers: `cluster_share > 30%`, `top10 > 30%`, `supply_handoff > 25%`, `fdv / real_liq > 15x`, `dump_clock <= 60s`. Calibrated against `$KIMCHI`, V2 factory, and `$LIBRA` before dump, plus 24h survival-monotonicity check. |
| `apex/meme_desk/meme_desk_suite.py` | Unified `M1–M10` dispatcher & causality verifier | Covers `M1` block-0 sniper, `M2` latency-gated factory racer (stays OFF & exports blacklist when `median_exit_ms >= median_factory_dump_ms`), `M3` smart-wallet copy (excluding insiders/bundlers), `M4` graduation momentum, `M5` HL short-the-rot, `M7` multi-launchpad, `M8` CEX-listing sniper (`Binance`/`Upbit`/`Coinbase`/`Bybit`/`OKX` public announcements), `M9` KOL pre-call wallet copy, `M10` unlock shorts. |

### 1.2 Exact `Decimal` Cost Model (`SolanaMemeCostBreakdown`)
- Priority fee (`SOL`), Jito tip (`SOL`), constant-product bonding-curve price impact (`k = v_sol * v_tok`), and launchpad trading fee (`100 bp` default for `pump.fun`).
- Matched control for `M1`/`M7`: deterministic random clean launch at the identical slot delay (`ShadowRunner._choose_control`).
- Verification ladder: 3–5 days shadow on real slot data -> explicit owner approval (Hard Line 3) -> 7 days micro-live at `0.2–0.5 SOL` cap with 5-consecutive-loss kill switch.

---

## 2. Complete Detective File (`H1–H16` in `apex/detective_h1_h16.py`)

Each hole is registered as its own independent trial on the legal trading side of Hard Line 1 (`enforce_hard_line_1_intent` refuses any forbidden creator-side or price-pushing action):

- **Trade Against Fakers (`H1–H3`):**
  - `H1` Wash-volume radar (Gotbit enforcement, circular `A->B->A`, shared funder, flat holders + rising volume, round-size repeats -> `SHORT_PERP_AND_BLACKLIST` or `VETO_LONG_ONLY`).
  - `H2` Bundler remaining-balance exit tracker (`SHORT_AHEAD_OF_UNLOAD`, unblocked risk-reduction `COVER_INTO_DUMP`).
  - `H3` Real two-sided post-only MM quote/inventory engine (`bid < ask`, `no_wash_self_match=True`, `plane="apex_trading"`, `aggregate_public_book=True`, adverse-selection + maker fee/rebate breakeven spread check, auto `PULL_BOTH`).
- **Own the Venue (`H4`):** HIP-3 staking hurdle (`500,000 HYPE × price × hurdle APR + opex`), standard (`9/3 bp`) vs growth (`0.9/0.3 bp`) vs routed builder (`2.5 bp`), plus launchpad creator-fee ROI comparison.
- **Funding & Settlement Loops (`H5–H8`):** `H5` settlement-hour drift (CEX 4h/8h vs HL hourly), `H6` schedule-mismatch carry (dynamic interval switch with strict publication timestamp), `H7` funding-cap dislocation convergence (HL `0.5%/h` cap release), `H8` new-listing extreme funding carry (hedged).
- **Unified Flow Calendar (`H9–H13` via `UnifiedFlowCalendar`):** `H9` TGE/airdrop dumps, `H10` CEX spot delistings vs HL perp (separate from failed futures-delist HL_EDGE §140; dedicated `prefix_sha256` window proof closing Gap G3), `H11` index/ETF & HL `xyz:` equity rebalances (dedicated `prefix_sha256` window proof closing Gap G3), `H12` Deribit Friday 08:00 UTC expiry pins, `H13` Korea/Upbit premium sentiment, prefunded kimchi arb & listing pop feeding `M8`.
- **Speed Holes (`H14–H16`):** `H14` Jito post-swap backrun arb (`is_backrun_only=True`, `public_post_swap=True`), `H15` cross-chain bridge congestion gap (`legs_holdable=True`), `H16` slow prediction-market speed arb (`source_visibility == "PUBLIC_OFFICIAL"` and `is_publicly_verifiable is True`).

---

## 3. Weather Markets (`I2`), `TWAP-Follow` & `Depeg-With-Redemption`

### 3.1 Weather Markets (`apex/weather_markets.py`)
- Exact `Decimal` ensemble bucket probability conservation (`sum(p_i) == Decimal("1")` bit-for-bit across `NOAA_GFS`, `NOAA_NBM`, and `ECMWF_ENS`/`ECMWF_IFS` for both temperature `TMAX_F`/`TMIN_F`/`TMAX_C`/`TMIN_C` and precipitation `PRECIP_IN`/`PRECIP_MM`).
- Public API payload parsers for Polymarket Gamma/CLOB (spread + taker fee) and Kalshi Trade-API v2 (parabolic fee `ceil(0.07 * P * (1-P) * 100) / 100`), with deterministic multi-venue offline fixtures and optional dependency-injected read-only `fetcher(url)` (keeping zero network imports in `apex/weather_markets.py`).
- Pass bar: positive net edge after fees & spread, Brier Skill Score `BSS > 0` vs market-implied probabilities, strict `forecast_run_ts < decision_ts < settlement_ts`, and 5-perturbation `prefix_sha256` proof.

### 3.2 `TWAP-Follow` & `Depeg-With-Redemption` (`apex/twap_depeg_engines.py`)
Closes **Gaps G1, G2, G4, and G5** from `docs/pending/TWAP_FOLLOW_AND_DEPEG_REDEMPTION_SPECS.md`:
- **G1:** Rebuilds TWAP `executed_notional_at_t`, `remaining_notional_at_t`, and `status_at_t` strictly from child fills & status transitions with `recv_ms <= now_ms` after the `5,000 ms` visibility lag, proven via `prove_twap_fill_log_causality`.
- **G5:** Enforces `O4` (`ALERT`/`CRITICAL` block, `WATCH` 0.5x size), `H1` (`wash_score >= 0.40` block), and `O2` (`pressure >= 0.50` opposing / `>= 0.80` either block) vetoes inside `evaluate_twap_follow_causal`; risk reductions & `min(4*ATR20, 25%)` hard stops are never blocked.
- **G4:** Enforces Depeg-With-Redemption `< 0.97` ONLY when a verified on-chain `1.00` (or contract NAV) redemption path exists within `N <= 14` days, backing `>= 1.00`, caller eligible, rail unpaused, valid non-zero contract address, and stored `evidence_sha256`. Hard-refuses algorithmic/unbacked designs. Applies full parity equation `Pi = V_red - P_mkt - gas - swap_fee - redemption_fee - time_value_cost - counterparty_haircut` (`50 bp` PSM, `75 bp` LST queue, `100 bp` bank rail, `200 bp` synthetic) with exact simple APR, compounded recovery IRR, `2x` cost stress, unblocked post-entry exit on pause/under-backing, and `C06` Distress×Carry overlay (never overriding solvency refusals).
- **G2:** Dedicated `prove_depeg_causality` verifying bit-for-bit `prefix_sha256` invariance under post-cutoff price, backing, pause, and capacity mutations.

---

## 4. All 15 Cross-Desk Couplings (`C01–C15` in `apex/couplings_c01_c15.py`)

Every coupling from `APEX_MASTER_STRATEGY.md` §8 (`C01–C08`) & §14 (`C09–C15`) is registered as its own trial and **strictly gated on terminal solo verdicts** (`SoloVerdictRegistry`, `decided_at_ms <= decision_ts_ms`):

| Code | Alias | Constituent Solo Components | Role |
|---|---|---|---|
| `C01` | `Shield×Perps` | `meme_shield`, `hl_meme_perps` | Alpha short |
| `C02` | `ROC×Carry` | `roc_reset`, `carry` | Trend-gated carry |
| `C03` | `Whale×ROC` | `wallet_book`, `roc_reset` | Whale-confluence trend |
| `C04` | `TWAP×Fade` | `twap_follow`, `weekend_fade` | Defensive veto (unblocked) |
| `C05` | `Weather×Energy` | `weather_markets`, `hl_xyz_energy` | Cross-desk weather->energy |
| `C06` | `Distress×Carry` | `depeg_redemption`, `carry` | Distress + panic funding |
| `C07` | `Shield×M1×M3` | `meme_shield`, `meme_m1`, `meme_m3` | 2x confluence / unblocked Shield exit |
| `C08` | `M2-Inverse` | `meme_m2`, `meme_m1`, `meme_m3`, `meme_m4` | Factory blacklist export (unblocked) |
| `C09` | `Rate×Carry` | `rate_r2`, `carry` | European box financing (`>= 2%` spread) |
| `C10` | `BoxSpike×All` | `rate_r1_box`, `portfolio_risk` | Global stress deleveraging (unblocked) |
| `C11` | `O2-Veto×Fade` | `liq_o2`, `weekend_fade` | Cascade continuation veto (unblocked) |
| `C12` | `G2×M5` | `ground_truth_g2`, `meme_m5` | High-conviction on-chain rot short |
| `C13` | `S3×ROC` | `session_s3`, `roc_reset` | Session-drift-gated trend |
| `C14` | `O1×Meme` | `liq_o1`, `meme_desk` | Collapse exit + O1 liq route (unblocked) |
| `C15` | `G1×S1` | `ground_truth_g1`, `session_s1` | Thermal gap in S1 overnight session |

- **Pass bar (each coupling graded separately after solo verdicts):** positive net Sharpe after realistic venue costs, survives `2x` costs and one-bar delay, beats solo baseline & random controls, `prefix_sha256` causal proof passes (including future solo-verdict mutations and caught leaky negative control), and sealed `content_sha256` / `snapshot_sha256` integrity passes.
