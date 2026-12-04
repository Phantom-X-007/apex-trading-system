# W61 A7: Meme Desk (Track B) and Detective File (Track E) gap audit

- **Date:** 2026-12-04. **Wave:** 61, track A7, Pure Lane A, one PR. **Base:** `feat/agent-desk` @ `fe9e9f18`.
- **Scope:** `docs/APEX_MASTER_STRATEGY.md` §2/§2B (Meme Shield, M1-M10), §14/§14B (H1-H16, "Where the line stays"), §15 Tracks B and E.
- **Method:** located every module, grepped non-test paths for stubs/TODO/`NotImplemented`/unseeded randomness/fake data, read each scorer against the spec, checked shadow mode, causal proof, cost modelling and tests, then ran the existing suites.
- **Baseline before this PR:** `tests/test_meme_shield_and_desk.py`, `test_wave40a_detective_file_h1_h16.py`, `test_wave40h_meme_m7_m10_expansion.py`, `test_wave49_w2b_meme_detective_weather_couplings.py`, `test_detective_funding_and_flow.py`: **341 passed**.
- **Hard line 1 held:** nothing here (or anywhere audited) builds launch bundling, wash volume, coordinated dumps or oracle pushing. `apex/detective_h1_h16.enforce_hard_line_1_intent` refuses those intents.

## Status legend

| Status | Meaning |
|---|---|
| **BUILT-PAPER** | Code, fixture tests, causal guard and paper/shadow mode present. Not yet run on real recorded data. |
| **PARTIAL** | Built, but a named piece of the spec is missing (listed in "Exact gap"). |
| **FIXED-W61** | Was PARTIAL/GAP; closed in this PR (Lane A, paper only). |
| **BLOCKED** | Code is ready; what stops it is outside the repo. The unblocker and who does it are named. |
| **LANE-B** | The remaining work sits in a sealed/live-signing folder; written up in `W61_MEME_LANE_B_GAPS.md`. |

Common blockers, named once (master §5 rule "name blockers exactly"):

- **B-REG:** no M1-M10 or H1-H16 trial is in `docs/HL_EDGE.md` (`REGISTRY_TRIALS = 320` unchanged). Pending registrations exist (`meme_desk_m1_m10_h1_h2.md`, `WAVE40A_…`, `WAVE40H_…`, `detective_funding_loops_h5_h8.md`, `flow_calendar_and_twap_h9_h13.md`, `mm_and_speed_holes_h3_h14_h16.md`). Unblock: **owner** moves them into HL_EDGE before any real-data verdict.
- **B-FEED:** no live Solana launch tape on this PC. Unblock: **owner** opens Helius (Business) or Triton gRPC + an EU/NY server (master §2B infrastructure table); then `deploy/solana_laserstream_relay.mjs` writes `feed.jsonl`.
- **B-GO:** micro-live per module needs the **owner's** go and a capped hot wallet (hard lines 2-3).

## Track B: Meme Desk

| # | Item | Module(s) | Status | Exact gap |
|---|---|---|---|---|
| B1a | `meme_recorder` (launch feed, first 120 s, shield score, append-only) | `apex/meme_desk/meme_recorder.py` (hash-chained, 5 launchpads), `apex/meme_desk/recorder.py` (typed JSONL replay), `deploy/solana_laserstream_relay.mjs` (decoder → `feed.jsonl`) | **FIXED-W61** (producer) / BLOCKED B-FEED | The relay's `feed.jsonl` was consumable only by the JS bot; the Python shield/recorder/shadow runner had **no producer adapter** ("normalize in the producer", `meme_desk_m1_m10_h1_h2.md`). Closed by `apex/meme_desk/feed_frame_bridge.py`: strict decoder of the relay contract, `score_feed()` writes `ScoredSnapshot` rows to `Recorder`, torn-tail-safe resumable cursor. Still needs the live feed (B-FEED). |
| B1b | Deployer reputation DB | `apex/meme_desk/deployer_graph.py` (`DeployerReputationDB`, 3-hop graph, V2/V3/V4 seeds, JSONL export/import, causal proof) | BUILT-PAPER | Seeds are the documented V2/V4/LIBRA signatures only; **no ingest of published rug/factory lists** (e.g. the V2 comment list, Bubblemaps exports). Data, not code: owner/analyst supplies the list file; `ingest_funding_edge`/`add_factory_seed` take it. |
| B1c | `meme_shield` (12 checks, <50 ms gate, exit triggers) | `apex/meme_shield.py` (+ Rust kernel via `apex.core_bridge`) | BUILT-PAPER | (1) Label check covers $KIMCHI, V2 factory, $LIBRA fixtures; **"published rug lists" label set absent** (data). (2) `calibrate_survival_monotonicity` has **no 1,000-mint floor** (passes on 2 samples) and **no 24 h "dead" outcome labeller** exists; spec says "on 1,000 recorded mints". Leave the function; add the floor + labeller when B-FEED data exists (registered threshold first). (3) H1 wash scorer gap → see E1. |
| B2 | Solana/Jito execution adapter, simulation + shadow first | Python: `apex/meme_desk/shadow_runner.py` (paper fills on executable quotes, tips, fees, impact, lots, paired clean control); JS: `meme_jito_bot/` (shadow telemetry + Wave 58 armed executor, disarmed) | BUILT-PAPER / LANE-B | Python shadow had no way to read relay quotes; **closed** by `feed_frame_bridge.decode_quote` (lamports/`priceUnits` → exact SOL `ExecutableQuote`, tip, network fee, venue fee). Landing-latency measurement is forward-only (B-FEED). Live signer is Lane B. |
| B3 | M1 block-0 sniper | `sniper_engine.plan_sniper`, `exit_ladder` (2× half, 35 % trail, dev/top-5 exit, 10 min stop) | BUILT-PAPER | Shadow 3-5 day run blocked by B-FEED + B-REG. |
| B4 | M3 smart-wallet copy | `copy_grad_rot.rank_wallets` (30/90 d, follow delay, factory/bundler exclusion), `plan_wallet_copy`, `decayed_wallet_hit_rate` | BUILT-PAPER | Needs ≥30 d of closed wallet trades from the tape (B-FEED). |
| B5 | M4 graduation momentum | `copy_grad_rot.plan_graduation` | BUILT-PAPER | Same. |
| B6 | M2 ride-the-factory latency test | `sniper_engine.plan_factory_ride` (median exit < median dump gate, inverse blacklist on fail) | BUILT-PAPER / BLOCKED | Latency samples (`FactoryLatency`) must be measured from real slots; none exist (B-FEED + server). Gate is correct: stays off until measured faster. |
| B7 | M5 short the rot (HL meme perps) | `copy_grad_rot.plan_short_rot` (+ `apex/meme_perps.py`, HL_EDGE §117 generic failure) | BUILT-PAPER | Distinct registration still pending (B-REG). On-chain rot inputs need B-FEED. |
| B8 | Shadow report → owner, micro-live go per module | — | BLOCKED B-GO | No shadow result exists yet to report. |
| B9 | M7 multi-launchpad / M8 CEX-listing | `sniper_engine.LAUNCHPADS` (pump.fun, letsbonk, zora, clanker, four.meme), `m7_m10_expansion_engine.py`, `copy_grad_rot.plan_listing` | BUILT-PAPER | Base/BSC feeds not in the relay (Solana only). M8 has **no listing-announcement recorder**: `apex/data/notices.py` records Binance monitoring tags and spot *delistings* only, and `apex/live_recorders_suite.py` records the Upbit/Binance KRW premium (H13), not Upbit/Binance/Coinbase *listing* notices with receipt time. Needs a public-announcement listing recorder (Lane A, public endpoints) before any M8 latency claim. |
| B10 | M9 KOL wallets / M10 unlock shorts | `copy_grad_rot` (`KOLRoster`, `plan_unlock_short`), `m7_m10_expansion_engine.py`, `apex/data/unlocks.py` | BUILT-PAPER | KOL roster is caller-supplied (no curated, dated roster file). Unlock data is sealed before 2025-01-01 per the engine; forward data blocked on B-REG. |
| M6 | Honest launch | — | N/A (owner's call, not a trading module) | Nothing to build. |

## Track E: Detective File

| # | Item | Module(s) | Status | Exact gap |
|---|---|---|---|---|
| E1 | H1 wash-volume radar → short the fake | `meme_shield.score_wash_volume` (raw window, booleans); `detective_file_h1_h16_engine._h1` (ratio score); `detective_h1_h16.evaluate_h1_raw_wash_window` | **FIXED-W61** (Lane A) / LANE-B (JS twin) | Three gaps, all closed by `apex/meme_desk/wash_bundler_tape.py`: (a) A→B→A round trips were checked on token **transfers only**: a wallet pair trading back and forth, or a **self-trade**, was not flagged. (b) The engine's `circular_flow_ratio`, `shared_funder_ratio`, `round_repeat_ratio`, `volume_multiple`, `holder_growth_ratio` had **no extractor** from the tape. (c) `WashStatus.ceased` (the "fake volume stops" trigger) had to be **supplied by hand**; now `detect_wash_cessation` derives it. Still open: Gotbit/"busted MM" token list (data; the engine accepts `enforcement_published_ms`). JS `washVolumeRadar` has gap (a) too → Lane B doc. |
| E2 | H2 bundler exit tracker | `meme_shield.track_bundler_overhang`; engine `_h2` | **FIXED-W61** (Lane A) / LANE-B (JS twin) | (a) Overhang counted **original bundle buyers only**: a bundler handing its stack to a fresh wallet (V4 pattern) vanished from the overhang. (b) **No unload velocity and no exit projection** (`BundlerProjection` had to be supplied). (c) Engine `_h2` balances had no extractor. Closed by `track_bundler_unload` (transitive hand-off cluster, receipt-causal per frame, velocity, ceiling ETA → `BundlerProjection`, `evaluate_h2_from_tape`). |
| E3 | H5 settlement-hour drift | `apex/detective_funding_loops.py` (`backtest_h5_settlement_drift`, 200-draw random-hour control, 1-bar-late and 2× cost stress, `run_local_data_study`) | BUILT-PAPER | Bybit/OKX funding history not on the PC (Track F #8); verdict blocked on B-REG. |
| E4 | H6 schedule-mismatch carry | same (`evaluate_h6_schedule_mismatch_carry`) | PARTIAL | Point-in-time evaluator only; **no backtest/replay harness** like H5/H7's. Needs multi-venue funding history (same data blocker as E3). |
| E5 | H7 funding caps | same (`evaluate_h7_funding_cap_dislocation`, `backtest_h7_extreme_convergence`, `h7_signal_prefix_sha256`) | BUILT-PAPER | Related registered work: HL_EDGE cap-switch study (`apex/cap_switch.py`). |
| E6 | H8 new-listing first hours | same (`evaluate_h8_new_listing_carry`) | PARTIAL | Evaluator only; **no listing-hour replay** (needs HL new-listing funding tape). |
| E7 | H9-H13 flow calendar as one event recorder | `apex/flow_calendar_desk.py` (H9-H13 + TWAP/depeg), `detective_h1_h16.UnifiedFlowCalendar` (+ prefix proof), recorder `apex/live_recorders_suite.normalize_flow_calendar_events` | BUILT-PAPER | `UnifiedFlowCalendar` gates on `announced_at_ms` only: **no separate receipt stamp**, so a late-ingested announcement is treated as known at publication (fine for replay of official timestamps, wrong for forward latency claims). Record receipt time before any M8/H13 latency claim. |
| E8 | H14 backrun | `apex/real_mm_and_speed_holes.evaluate_h14_backrun_arb` (`is_backrun_only`), JS shadow `backrun_opportunity` in `meme_jito_bot` | BUILT-PAPER / LANE-B | Bundle submission is Lane B; landing data forward-only. |
| E9 | H15 cross-chain gaps | `real_mm_and_speed_holes.evaluate_h15_cross_chain_gap` (Decimal, both legs holdable); `apex/strategies/cross_chain_bridge_arb.py` | BUILT-PAPER | The strategies twin uses `float` amounts (research module owned by another agent; not touched). |
| E10 | H3 real market making / H4 own venue: feasibility memo | `docs/pending/H3_H4_MM_AND_OWN_VENUE_FEASIBILITY_MEMO.md` (+ `docs/FEASIBILITY_H3_MM_AND_H4_OWN_VENUE.md`), models in `real_mm_and_speed_holes.py` / engine `_h3`/`_h4` | BUILT (memo delivered) | Owner decision pending per memo §5 (H3A shadow GO / live NO-GO; H4A defer). |
| E11 | H16 slow prediction markets | `real_mm_and_speed_holes.evaluate_h16_slow_prediction_market` | BUILT-PAPER | Public-source only; forward data. |

## Stub / fake-data sweep (non-test paths)

- No `TODO`/`FIXME`/`NotImplementedError` in the audited modules.
- Every `random` use is a **seeded** shuffle/poison for causal proofs or explicitly labelled synthetic fixtures (`m7_m10_expansion_engine` "Explicitly synthetic verification fixtures only (NEVER reported as real P&L)", `meme_listing_unlock_alpha` `is_synthetic_stress: True`). None is presented as a measured result.
- All audited modules set `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`; none imports `apex.live`.

## What this PR completed (Lane A, paper only)

1. `apex/meme_desk/feed_frame_bridge.py` — relay `feed.jsonl` → `ShieldSnapshot` + `ExecutableQuote`; exact amounts (no float/exponent/unsafe-int literals, duplicate keys refused), receipt-causal (future events fail the frame closed; receipt before source refused), Drift refused, launchpad normalisation, inverse encoder for replay tapes, resumable torn-tail-safe reader, `score_feed` → `Recorder`.
2. `apex/meme_desk/wash_bundler_tape.py` — H1 tape features (trade + transfer round trips, self-trades, shared funder, exact-size repeats, volume multiple, holder growth), engine H1 mapping, tape-derived cessation status, H2 transitive bundle cluster with velocity and exit projection, engine H2 mapping, `prove_tape_causality` (prefix_sha256 invariance under drop/append/mutate/shuffle).
3. `tests/test_w61_meme_feed_bridge_and_tape.py` — 42 tests (roundtrip parity on all four shield label fixtures through the wire format, fail-closed decoding, torn tail/resume, recorder replay, the two legacy-scorer gaps demonstrated side by side, cessation → shield short, H2 short/cover, causality).

Thresholds fixed in code before any real-data run (no tuning): circular ≥ 0.20 of notional, shared funder ≥ 0.50 of buyers, exact-size repeat ≥ 0.50 of trades (≥ 3 repeats), ≥ 10 SOL per trader, cessation = ≥ 2 prior windows with ≥ 3 flags and current volume ≤ 25 % of their mean. Known false-positive risk: launchpad UI preset sizes (0.1/0.5/1 SOL) inflate exact-size repeats; that component is one of six flags and 20 % of the engine score. To be measured, not tuned, once B-FEED data exists. These are features, not a registered trial: any verdict on them goes through B-REG first.

## Next steps (ranked)

1. **Owner:** B-FEED (Helius/Triton + server) → relay writes `feed.jsonl` → `feed_frame_bridge.score_feed` records every mint on day one.
2. **Owner:** move the pending Meme Desk / Detective File registrations into HL_EDGE (B-REG), including the W61 H1/H2 tape features as part of the H1/H2 trials.
3. Lane A follow-ups: 24 h outcome labeller + 1,000-mint floor for calibration; receipt stamp on `UnifiedFlowCalendar`; H6/H8 replay harnesses once multi-venue funding history lands.
4. Lane B: see `W61_MEME_LANE_B_GAPS.md`.

## W61 A12 update (2026-12-04)

Closed in Lane A, paper only (details: `W61_H6_H8_REPLAY_AND_MEME_OUTCOMES.md`):

- **E4 H6** -> BUILT-PAPER: `apex/detective_funding_replay.replay_h6_schedule_mismatch` (causal schedule, realised settlements, random-direction control, late and 2x stresses, prefix proof). Verdict blocked on B-REG only: 82 overlap coins of recorded funding exist.
- **E6 H8** -> BUILT-PAPER / BLOCKED: `replay_h8_listing_carry` with a mature-window control. Only 8 HL listings are inferable from local caches and no listing-hour depth is recorded (LB10).
- **E7 flow calendar** -> FIXED: `FlowCalendarEntry.received_at_ms`; visibility gates on receipt when stamped; `latency_to_act` / `latency_report`.
- **B1c calibration** -> FIXED (code) / BLOCKED B-FEED: rule `dead_at_24h.v1` labeller and the 1,000-mint floor (`shield_outcomes.calibrate_dead_at_24h`; `meme_shield.calibrate_survival_monotonicity` now returns `verdict`, `INSUFFICIENT_SAMPLE` below 1,000). Needs LB11 terminal probes.
- **B9 M8 recorder** -> BUILT-PAPER: `apex/meme_desk/listing_recorder.py` (Binance, Upbit, Bybit, OKX, Coinbase products; receipt and publication clocks kept apart; torn-tail resume). Not scheduled yet (LB8); endpoint shapes unconfirmed until the first `--network` poll.
