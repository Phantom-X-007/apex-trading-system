# W61 research gap audit: Tracks A, D and F (`docs/APEX_MASTER_STRATEGY.md` section 15), item by item

- **Wave / track:** Wave 61 A6, Pure Lane A. Read-only audit of `feat/agent-desk` at `fe9e9f18` (2026-12-04), plus one completed gap (section 4).
- **Method.** For each build item: find the module(s) and registration, then check (a) `NotImplementedError` / TODO / placeholder in non-test
  paths, (b) hardcoded fake data presented as a result, (c) a causal `prefix_sha256` proof, (d) realistic fees, funding, rounding and no mid
  fills, (e) a DSR / PBO / purged walk-forward verdict, (f) a forward book or a pending trial proposal, and (g) whether a real-data verdict is
  recorded (`reports/` on the PC, `docs/pending/*`). Grep across the modules found **zero** `NotImplementedError` and **zero** TODO/FIXME
  markers in any module below; every "synthetic"/"sample" hit is a labelled fixture (`origin: "SYNTHETIC_FIXTURE"`, `SYNTHETIC_SAMPLE`,
  `build_offline_sample_timeline`), never a reported result. So the gaps below are about **evidence, data and protocol**, not stubs.
- **Not touched:** Lane B files, protected files (`docs/HL_EDGE.md`, `apex/trials.py`, ...), `apex/app/static/*`, Tracks B, C and E modules,
  `docs/AGENT_HANDOFF.md`. `REGISTRY_TRIALS = 320` unchanged.

Status key: **DONE** (built, measured, verdict recorded) · **MEASURED FAIL** (built, measured, failed its registered bar) ·
**BUILT, UNMEASURED** (code and registration, no real-data verdict) · **BLOCKED** (named external blocker) · **OPEN** (gap remains in Lane A).

## 1. Track A: HL / multi-venue

| # | Item | Module(s) | Status | Exact gap |
|---|---|---|---|---|
| A1a | V1 `roc_reset`, crypto book (Binance perps) | `apex/roc_reset.py`, `docs/pending/roc_reset_v1.md`, `tests/test_roc_reset_and_breakers.py` | **MEASURED FAIL** | None in code. Dev Sharpe 1.06 (late 1.04, 2x cost 1.00, DSR 0.007 at 320 trials) then **holdout -0.40** (2025-01..2026-09, opened once, `reports/roc_reset_holdouts_opened.txt`). Has prefix proof, spell-matched control, fees, funding. |
| A1b | V1 `roc_reset`, HL xyz stand-ins (ETFs) | same | **MEASURED FAIL** | Dev Sharpe -0.20 (2007-2018), holdout never opened (correct). |
| A1c | V1 `roc_reset`, MT5 indices/metals/FX | same (book not wired) | **BLOCKED** | No D1 export: registration asks for `data/mt5_d1/<SYMBOL>.csv` from the IC Markets **demo** terminal (owner opens the demo account). Code path for a third book does not exist yet; add it only when the data exists. |
| A1d | V1 couplings (trend gate for carry, x weekend fade, x wallet_book, BTC-MA200 regime switch) | none | **OPEN** | Section 1 says register each only after the solo verdict, which is now in (fail). No `docs/pending` registration for any of the four exists. Next: register "ROC-reset/MA200 state as a carry-leg filter" (coupling 2) first: it asks a second, non-price question. |
| A2 | `weather_markets` recorder + pricer (I2) | `apex/weather_markets.py`, `apex/prediction_weather_live_edge.py`, `docs/pending/weather_markets_i2.md`, `tests/test_liq_ground_truth_weather.py` | **BUILT, UNMEASURED** | Pricer, Kalshi/Polymarket fee models, prefix proof, Brier tracker exist; injectable fetch. Tape `data/recorders/prediction_weather_resolutions.jsonl` has **202 rows**, mostly `OPEN` forecasts. Bar needs **>= 100 resolved station-day markets**; no DSR/Sharpe verdict can be read yet. **No archived NOAA/ECMWF forecast history** is in `data/`, so a backtest is impossible; forward only. Blocker: time (resolutions accrue daily) plus Polymarket/Kalshi accounts for trading. |
| A3a | TWAP-follow registration + engine | `apex/twap_depeg_engines.py` (G1/G4/G5), `docs/pending/TWAP_FOLLOW_AND_DEPEG_REDEMPTION_SPECS.md`, `apex/twap_lifecycle.py` | **BUILT, UNMEASURED** | Registered forward-only with a **60-event floor** before any read; causal fill-log reconstruction and prefix proof exist. No count of recorded TWAP events is reported anywhere (the spec notes `fwd_desk` recorder starvation `E13`/`Y05`). Next: a read-only event counter over the `twap_lifecycle` tape (count only, no returns) so the 60-event read is scheduled. |
| A3b | Depeg-with-redemption registration + engine | same + `stablecoin_depeg_bot/` (dry-run) | **BUILT, UNMEASURED** | Parity-margin equation and per-rail haircuts built; `data/recorders/stable_depeg_kimchi_episodes.jsonl` has **4 rows**. No event study possible until episodes accrue. Forward only. |

## 2. Track D: Ground-Truth + Session desks

| # | Item | Module(s) | Status | Exact gap |
|---|---|---|---|---|
| D1 | S3 crypto session decomposition | `apex/sessions/session_desk.py` (`run_s3_crypto_decomposition`), `docs/pending/session_desk_s1_s3.md` | **was OPEN; built and MEASURED FAIL in this PR** (section 4) | The decomposition scored all 11 sessions on the **whole sample** with **certain fills at the open** (fee-only bound) and had **no rule for which session to trade**, no PBO and no walk-forward (grep: `pbo` 0, `purged`/`walk-forward` 0). No real-data S3 report was saved anywhere. Closed by `apex/sessions/s3_selection.py`. |
| D1b | `hour_season` (241) maker-only re-run (F7 inside S3) | `apex/sweep_14c_closure_engine.run_hour_season_maker`, Wave 40-G | **MEASURED FAIL** | Queue-model maker Sharpe -0.75 basket / -0.64 BTC / -0.01 ETH on 2020-23; fee-only bound below 0.75 too. |
| D2a | S1 HL xyz overnight vs intraday | `session_desk.run_s1_xyz_overnight` | **BUILT, MEASURED (gross only), no saved report** | Stance audit (`docs/FULL_APP_OPERATING_STANCE_AUDIT_2026-11-29.md` row 8) records +19.3 %/yr gross overnight spread eaten by ~10.1 %/yr xyz funding; that run is **not saved** in `reports/` and xyz history is survivors only. Uses 4h bars (boundary approximation disclosed). Next: export MT5 **demo** D1/H1 for a funding-free multi-year S1; save the report. |
| D2b | S2 cross-sectional tug of war | `session_desk.run_s2_tug_of_war` | **BUILT, MEASURED (short sample), no saved report** | Stance audit: maker Sharpe +0.43 on 285 days (below 0.75, under 100 events of cross-section history); no PBO (one variant, so PBO is not the issue) and no saved report. Blocker: longer history (MT5 demo export or US stock overnight data). |
| D3a | G2 unlock / team-wallet tracker | scorer `apex/ground_truth/thermal_and_onchain.score_g2_unlock_inflows`; `apex/lockup_short.py`; `apex/data/unlocks.py` | **BUILT (scorer), DATA OPEN** | Scorers are pure and point-in-time with prefix proof. **No on-chain team/VC-wallet recorder exists** (only an unlock calendar, `apex/data/unlocks.py`); `data/recorders/ground_truth_flows.jsonl` has **1 row**. `lockup_short` (296) had 0 events. Blocker: an EVM/Solana indexer (Alchemy/QuickNode or Helius, owner accounts). |
| D3b | G2 stablecoin mints, miner stress, protocol revenue, CEX reserves | `score_g2_stablecoin_mints`, `score_g2_miner_stress`, `score_g2_protocol_reality`, `score_g2_cex_reserve_withdrawals` | **BUILT (scorers), DATA OPEN** | Same: scorers and causality proof only; no recorder, no event study, no registration of a traded rule with a bar beyond `docs/pending/ground_truth_g1_g2.md`. `data/llama` exists on the PC and could feed protocol revenue: the cheapest next step. |
| D4a | G1 AI data-centre registry + thermal pipeline | `apex/ground_truth/g1_g3_public_recorders.py` (site catalog, STAC Landsat query, injectable transport) | **BUILT, UNMEASURED** | `data/recorders/g1_g3_ground_truth.jsonl` has **4 rows**. Few earnings events a year; no event study possible yet. Blocker: Earth Engine/USGS sign-up (free) and time. |
| D4b | G3 grid queues and permits | same (`record_g3_grid_interconnection_queue`) | **BUILT, UNMEASURED** | Recorder exists; same 4-row tape. Cross-check use only. |

## 3. Track F: the 14C top 10

| # | Item | Module(s) | Status | Exact gap |
|---|---|---|---|---|
| F1 | `carry_sameday` forward record + live switch + server | `apex/carry_sameday_and_glide_study.py`, `docs/pending/carry_sameday_phase_a_and_seven_tranche.md` | **BUILT, OWNER OPEN** | Phase-A coverage gate (`READY_FOR_OWNER_LIVE_SWITCH` / `COLLECTING` / `BLOCKED`) built; needs 28 forward days. Live switch and Tokyo VPS move are owner / Lane B acts. |
| F2 | "Buy the breakers" (inverse of 141) | `apex/buy_the_breakers.py`, `docs/pending/buy_the_breakers_inv141.md` | **MEASURED FAIL** | Judged on 141's unopened holdout only, as the owner required: 29 events, mean net +0.08 %, t 0.26, double cost -0.11 %: **FAIL**, shock cross-section family closed. The registration says the forward recorder "is not built in this PR"; with the holdout failed, no forward book is warranted. |
| F2b | `absorb_gate` (209) opposite, fresh data only | `apex/absorb_gate.py`, `docs/pending/absorb_gate_inv209_fresh.md` | **REGISTERED, WAITING ON FRESH DATA** | One-read registration exists; no read recorded. |
| F3 | Weekend fade size ramp | Lane B `apex/live/stack_exec.py` (PR #292) + Lane A twin `sweep_14c_closure_engine.evaluate_fade_size_ramp` | **DONE (step 1 live)** | Record accrues from 2026-11-29; nothing in Lane A to do. |
| F4 | `vol_premium` on real Deribit data + wing hedge + regime gate | `apex/vol_premium_catbond.py`, `docs/pending/vol_premium_deribit_wing_hedge.md` | **BUILT ON PROXY, BLOCKED** | Measured only on the Binance BVOL proxy (`BVOL_PROXY_NOT_REAL_DERIBIT_CHAIN`); box-stress input is a causal vol proxy (`CAUSAL_VOL_STRESS_PROXY_PENDING_R1_BOX_TAPE`). Blocker: Deribit account and historical 4-leg chain quotes (`data/recorders/deribit_options_surface.jsonl` has 4 rows). |
| F5 | Stop / throttle study | `apex/stop_throttle_study.py`, `apex/strategies/stopgrid*.py`, `docs/pending/stop_throttle_regime_study.md` | **MEASURED, PARTIAL FAIL** | Holdout opened once: stop fires -91 %, whipsaw drag -92 %, Sharpe 1.45 vs legacy 0.67 (pass), but **throttle still binds 86.7 % of days against a < 35 % bar (FAIL)**. Promotion and live parameters are Lane B / owner. Proxy book, not the live book. |
| F6 | Cascade-follow (inverse of C244, O2) | `sweep_14c_closure_engine.run_cascade_follow` | **MEASURED FAIL (development)** | Down side gross -36 bp/trade on 2020-23; up side +1.41 on build, +0.01 on test. Magnet half needs a live liquidation map (Track C owns `apex/liq_desk`): forward only. |
| F7a | Maker-only `hour_season`, `lead_lag` | `sweep_14c_closure_engine.run_hour_season_maker`, `run_lead_lag_maker`, `apex/lead_lag_maker_study.py` | **MEASURED FAIL** | Wave 40-G: no book clears 0.75 even at the fee-only upper bound; adverse selection 2-3 bp. |
| F7b | Maker-only re-read of **cost-rejected idea families** | none | **OPEN** | 14C E: "re-read only those rejected for cost". No code or registration enumerates the REJECT families whose rejection reason was cost, or re-runs any on the maker kernel. Next: a machine-read filter over `docs/idea_triage.csv` (as `retriage_venue_families` does for VENUE) listing cost-rejected families, then one registration per family on `maker_kernel`. |
| F7c | S3 sessions at maker-only, selection-honest | `apex/sessions/s3_selection.py` (**new**) | **MEASURED FAIL (this PR)** | Section 4: all three books fail; the walk-forward picks long beta, not a session. |
| F8 | Bybit / OKX data -> `cross_venue`, `funding_exits` | `scripts/fetch_bybit_okx_archives.py`, `apex/cross_venue.py` | **BLOCKED** | OKX/Bybit DNS sinkholed on this PC (never routed around); no `data/bybit`, `data/okx`. Owner: Tokyo VPS. |
| F9 | VENUE re-triage | `sweep_14c_closure_engine.retriage_venue_families` | **DONE** | 4 of 9 families unblocked (17 entries). |
| F10a | `rotation_calm` data bug | `sweep_14c_closure_engine.verify_spot_market_identity`, `apex/fund/hl_shadow.restate_rotation_calm` (W53) | **DONE (code + restatement run)** | On the PC the poisoned file is set aside (`rotation_calm_daily.parquet.poisoned_2026-11-30`) and `rotation_calm_restatement_seen_dates_NOT_EVIDENCE.parquet` exists (2026-12-02). Days restated from seen dates are labelled not evidence; the clean forward record starts after the restart. |
| F10b | S20 (`statarb_band` control bug) | `apex/statarb_band.py` | **DONE** | NaN for an unrun control, `controls_read` gates, symmetry audit (Wave 40-G). The 2026-11-21 holdout cannot be re-controlled without a second opening: stays `FAILS HOLDOUT`. |

## 4. Gap completed in this PR: S3 session selection, selection-honest and at maker-queue fills

- **Registration first:** `docs/pending/s3_session_selection_wf_pbo.md`, committed (`05748809`) before the module or any real-data run.
- **Code:** `apex/sessions/s3_selection.py`; **tests:** `tests/test_s3_session_selection.py` (16, synthetic only).
- **What it adds over the session desk:** a walk-forward pick among the 22 candidates (11 sessions x long/short) with a 2-day embargo and
  yearly refits 2022-2025; CSCV PBO over the 22; a 200-draw random-pick control; the Wave 40-G post-only kernel (trade-through fills only,
  forced taker exits at the close, Binance funding as paid, no mid fills); stresses at double cost and one bar late; a `prefix_sha256` proof with
  a perfect-foresight negative control that the proof must catch. `data/lab/y2026` is refused by name. Funding comes from
  `data/funding_early` + `data/funding`, falling back to `data/funding_raw` (7 coins: CRV, JUP, STRK, STX, TAO, WLD, kPEPE), stamps floored to
  the second.

### Result

Run 2026-12-04 on the PC data (`python -m apex.sessions.s3_selection run --data-root <PC>/data`), report saved to the PC's
`reports/s3_session_selection.json` (gitignored; sha256 `e9c2dafd6772ae443b0296f78f39ed0aba74040266dc48d5f3584e9e4f38db3f`). 34 coins
(basket), 52,608 hourly bars for BTC/ETH, 2020-01-01..2025-12-31; walk-forward record 2022-01-01..2025-12-31.

**Causality proof (basket, cut 2023-07-01): passes.** `prefix_sha256` `f6fc91b0...ea8fb` equal before and after re-scaling the future; the
re-scaling changed the post-cut decisions; the perfect-foresight negative control changed its prefix hash (the proof catches a leak).

| book | walk-forward picks (2022, 2023, 2024, 2025) | WF Sharpe maker queue | 2x cost | 1 bar late | taker | gross | max DD | PBO | random-pick p95 | verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| basket | weekday long x4 | **+0.08** | +0.05 | +0.23 | +0.04 | +0.12 | 79 % | 0.05 | 0.16 (fails) | **FAIL** |
| BTC | hour 21-22 long, then weekday long x3 | **+0.58** | +0.47 | +0.81 | +0.43 | +0.74 | 47 % | 0.12 | 0.29 (beats) | **FAIL** |
| ETH | US 13-21 long x2, weekday long x2 | **-0.08** | -0.20 | -0.09 | -0.24 | +0.09 | 75 % | 0.13 | 0.24 (fails) | **FAIL** |

DSR at 320 trials is 0.00 for every book (PSR 0.56 / 0.88 / 0.43). Clauses failed: basket 1, 4, 6; BTC 1 and 6 (Sharpe 0.58 < 0.75, drawdown
47 % > 25 %); ETH 1, 2, 3, 4, 6. Active days 1,043-1,253 (clause 7 passes everywhere). Basket funding: 3,137 held settlement bars had no
recorded rate and were charged 0 (BTC and ETH: 0); that flatters the basket's longs slightly and does not change a FAIL.

**How to read it, without flattering it.**

- **The walk-forward does not find a session; it finds beta.** From 2023 on, every book picks `weekday_utc_long`: long 120 of 168 hours a
  week. That is nearly buy-and-hold, and the 47-79 % drawdowns are the crypto market's, not a session's. BTC's one-bar-late Sharpe (+0.81)
  beating its on-time Sharpe (+0.58) says the same: shifting the clock by an hour helps, so the clock carries no edge. Its control win (beats
  p95 0.29) is a long-bias win against random picks that are half short.
- **The low PBO (0.05-0.13) is not a pass for S3.** The in-sample best is stable (the long-biased candidates win every split), so the pick does
  not degrade out of sample. Stable beta is not overfit, and it is also not the effect S3 is about.
- **The only session with a gross signal is late US (21-24 UTC) long**, in-sample t 2.58 (basket) and 2.01 (ETH), gross Sharpe 1.05 / 0.82,
  but **0.30 / 0.15 after the maker queue**: the same "real before cost, gone after" fact as cluster 241 (hour 21-22), now on the registered
  3-hour window. It is information from an in-sample table, not a verdict.
- **Verdict: `s3_session_selection` FAILS on all three books. As registered, S3 session selection on Binance hourly at the HL base maker tier
  is closed.** Left open, and only these: a verified cheaper fee tier (a 0 bp / rebate tier is not in the repo) for the late-US window, and S1
  on HL xyz (another clock). No session list, refit date, threshold or fill setting was changed after the run.

## 5. Ranked next gaps (Lane A, no owner action needed)

1. **F7b:** list the cost-rejected REJECT families from `docs/idea_triage.csv` and register each on the maker kernel.
2. **A1d:** register the ROC-reset/MA200 carry-leg filter (coupling 2); the solo verdict is in.
3. **A3a:** a count-only TWAP event monitor over the `twap_lifecycle` tape so the 60-event read is scheduled, not forgotten.
4. **D3b:** protocol revenue from `data/llama` (on the PC) as the first G2 event study with data in hand.
5. **D2a/D2b:** save S1/S2 real-data reports (the stance audit quotes numbers that no file in `reports/` holds).

Owner-gated: MT5 demo export (A1c, D2), Deribit (F4), Tokyo VPS (F1, F8), on-chain indexers (D3a), Earth Engine (D4a).

## 6. Verification (run on this branch, 2026-12-04)

```
pytest -q tests/test_s3_session_selection.py                                  # 16 passed
pytest -q tests/test_lane_guard.py tests/test_live_reachability.py            # 27 passed
python -m apex.security_audit --root .                                         # PASS, 7/7 checks, 0 violations
python scripts/check_lane_guard.py --base feat/agent-desk --head HEAD          # PASS_LANE_A, 0 Lane B files
python -m apex.sessions.s3_selection run --data-root <PC>/data --out <PC>/reports/s3_session_selection.json   # section 4
```
