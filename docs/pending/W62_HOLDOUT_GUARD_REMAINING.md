# W62 F6: sealed-holdout readers not yet behind `apex/holdout_guard.py`

This is a proposal for the owner. It sits in `docs/pending/` and changes no protected file.

## What landed (PR "W62 F6 holdout date-window guard")
- `apex/holdout_guard.py` holds a registry of sealed holdout DATE windows (`SEALED_WINDOWS`). Each window names:
  - the data folders it covers;
  - its first and last day (both inclusive);
  - its source.

  It also provides `guard_frame` and `assert_no_holdout_rows`. These raise unless an `open_once` record exists for that window and purpose. It also provides `clip_to_development` for readers that are not registered studies.
- `apex/validation/holdout.open_once(..., windows=(...))` now records which windows an opening covers. Without the argument, the record is written exactly as before.
- `apex/fund/master_fund_ab_v2_upgrade.py` now clips data to development. It used to refuse the `y2026` folder by name but read `hl/d1` through 2026-09-30.
  - `REAL_WINDOW_END` is now 2025-06-30, the day before `hl_native_holdout` starts.
  - HL daily bars and HL funding are clipped out of `hl_native_holdout`.
  - Binance funding is clipped out of `binance_858_holdout`.
  - Each series is then asserted clean.
- `apex/max_profit_cherry_pick_allocator.py` no longer reads `data/lab/y2026`.
  - Its 1h session bars come from `lab/build`, `h1_fresh` and `live_hl`.
  - `hl/xyz/d1` closes are clipped out of `xyz_holdout`.
  - `hl/d1/PAXG` is clipped out of `hl_native_holdout`.

## Registered windows

| window | data folders | dates | source |
|---|---|---|---|
| `lab_y2026` | `lab/y2026`, `lab/y2026_ext` | 2026-01-01 to the end of the folder | HL_EDGE rebalance_clock "The holdout, locked. 2026 (data/lab/y2026 ...)"; each lab study's "held: data/lab/y2026 (2026-01..10)"; `strat_lab.WARM`; GROUND_TRUTH §3 |
| `hl_native_holdout` | `hl/d1`, `funding/hyperliquid_*` | 2025-07-01 to 2026-09-30 | HL_EDGE cluster 38 (holdout 2025-07-01 to 2026-04-03), later HL clusters (holdout 2025-07-01 to 2026-09-30); `hl_edge.HOLDOUT_START`/`BULK_END`. The end date is the **union** of the clusters' ends (see the questions below) |
| `binance_858_holdout` | `universe`, `funding/binance_*` | 2025-01-01 to 2026-09-30 | HL_EDGE "858 Binance perps ... holdout 2025-01-01 to 2026-09-30" (`apex/broad.py` data/universe); GROUND_TRUTH §5 |
| `xyz_holdout` | `hl/xyz` | 2026-07-01 to 2026-11-06 | `apex/hl_xyz.py:32`; GROUND_TRUTH §5 |

## Ambiguous windows (not registered, owner to settle)
- **Frontier `SEALED_FROM = 2026-09-01`.** Source: `apex/frontiers/common.py:39`, `apex/features/frontier_feature_store.py:74`, `apex/missed_frontiers_f01_f08_engine.py:63` and `apex/data_catalog.py:411`. No data folder and no end day are stated. A window that sealed every folder from 2026-09-01 would also seal the forward recorders. Agent memory has "sealed 09-01..11-22" for the Shizu lab, but no file in the repo says so.
- **HL_EDGE 141: 2024-01-01 to the end of `data/lab/y2026`, on `lab/build` + `lab/y2026`.** Source: `apex/shock_cross.py:9`, `apex/buy_the_breakers.py:8`. This holdout belongs to one registration. `lab/build` (2024-25) is the development set of every other lab study, so a firm-wide window would seal development data. The `lab_y2026` part is registered; the `lab/build` part is not.
- **`hl_native_holdout` end date.** Cluster 38 ends at 2026-04-03, other clusters at "the latest close" or 2026-09-30. The union (2026-09-30) is registered. Confirm, or split the window per cluster.

## Readers left as they are (allowlisted in `tests/test_w62_holdout_window_guard.py`)

The scan test covers every module under `apex/` that names `y2026`, `hl/d1` or `hl/xyz` (as a path string or as `"hl" / "d1"` path
parts). A module that names one of them without importing `apex.holdout_guard`, and is not listed below, fails the test. Line numbers
are the first lines naming the folder, as of 2026-12-04.

Counts: **37** y2026 modules and **38** hl/d1-or-hl/xyz modules remain (**75** rows; 5 modules are in both lists, so 70 distinct
files). Converted in this PR: **2**.

### A. y2026 named only as text, a forbidden name, or a list of coin names (no y2026 rows read)

| file:line | why it was not converted |
|---|---|
| `apex/app_stance_auditor.py`:595 | prose |
| `apex/idea_generator_guard.py`:422 | prose and signature tokens |
| `apex/research_jobs.py`:55 | a job comment; protected runner file (main agent only) |
| `apex/sessions/s3_selection.py`:53 | `FORBIDDEN_PERIODS = ("y2026",)` |
| `apex/cost_rejected_maker_reread.py`:23 | refuses period `y2026` by name |
| `apex/sweep_14c_closure_engine.py`:23 | refuses `y2026` (development only) |
| `apex/coupled_alpha_discovery_lab.py`:115 | `FORBIDDEN_PATH_PARTS` plus its own date cut |
| `apex/fund/lake_full_utilization_suite.py`:111 | `FORBIDDEN_PATH_PARTS` |
| `apex/p02_intraday_1h_grid_lab.py`:111 | `FORBIDDEN_PATH_PARTS` plus its own date cut |
| `apex/p05_unified_event_book.py`:18 | `FORBIDDEN_PATH_PARTS` plus its own date cut |
| `apex/p14_hl_maker_residual_book.py`:109 | `FORBIDDEN_PATH_PARTS` plus its own date cut |
| `apex/bayes_fresh2.py`:14 | globs the coin NAMES in `lab/y2026` to exclude them (`USED_ROOTS`); reads no rows |

Follow-up for the five `FORBIDDEN_PATH_PARTS` modules: switch them to `holdout_guard.clip_to_development`, so other folders in the
same windows (`hl/d1`, `funding`) are cut by date as well. That changes their reported numbers, so it is a separate, reviewed PR.

### B. Registered holdout readers with their own refusing guard (they write a `*_opened.txt` / `open_once` record)

| file:line | why it was not converted |
|---|---|
| `apex/buy_the_breakers.py`:8 | own opening (`reports/buy_the_breakers_holdout_opened.txt`); its jsonl record is mapped to `lab_y2026` in `LEGACY_RECORD_WINDOWS` |
| `apex/cap_study.py`:70 | own `open_once` (`reports/cap_study_holdouts_opened.txt`) |
| `apex/carry_sameday_and_glide_study.py`:119 | own opened marker (`carry_sameday_and_glide_holdout_opened.txt`) |
| `apex/shock_cross.py`:9 | own opened marker (`reports/shock_cross_holdout_opened.txt`) |
| `apex/vol_band_matched.py`:88 | own `open_once` (`reports/vol_band_matched_holdouts_opened.txt`) |

Follow-up: pass `windows=("lab_y2026",)` to their `open_once` calls, and call `guard_frame` on the y2026 frames. This is mechanical
once the owner confirms each study's window. Of these, only `buy_the_breakers` has a jsonl record today. Converting the others now
would make their re-runs refuse, because they have no window-named record.

### C. Studies that read y2026 as their held period with no opening record (not mechanical)

Each of these reads `data/lab/y2026` as the holdout of its own cluster, usually through `strat_lab.load_scored`. GROUND_TRUTH §5 lists
them as "not yet behind any refusing guard". Wrapping them needs one owner decision per cluster: name the registration, then either
map its past opening with evidence or retire the re-run path. Adding `open_once` now would count as a second opening. Several of them
are also re-run by tests on fixtures.

| file:line | note |
|---|---|
| `apex/band_sizing.py`:10 | unguarded study |
| `apex/bayes_band_audit.py`:7 | unguarded study |
| `apex/bayes_v2.py`:17 | unguarded study |
| `apex/bot_rules.py`:44 | unguarded study |
| `apex/cascade_fade.py`:15 | unguarded study |
| `apex/chassis_lab.py`:12 | unguarded study |
| `apex/hour_season.py`:19 | unguarded study |
| `apex/lead_lag.py`:18 | unguarded study |
| `apex/lead_lag_maker_study.py`:40 | unguarded study |
| `apex/meta_alloc.py`:10 | unguarded study |
| `apex/oi_div.py`:12 | unguarded study |
| `apex/pairs_arb.py`:15 | unguarded study |
| `apex/regime_gate.py`:39 | unguarded study |
| `apex/round_numbers_maker_study.py`:126 | unguarded study |
| `apex/sessions/session_desk.py`:1106 | y2026 bars passed in by the caller, reported as "diagnostic, previously opened" |
| `apex/strat_lab.py`:90 | the shared `WARM` loader; the natural single choke point once purposes are named |
| `apex/stress_committee.py`:1067 | unguarded study |
| `apex/throne_lab.py`:15 | unguarded study |
| `apex/trend_spread.py`:28 | unguarded study |
| `apex/vol_band.py`:12 | unguarded study |

### D. Readers of `hl/d1` or `hl/xyz` not yet classified

`hl/d1` is sealed by `hl_native_holdout` (2025-07-01 to 2026-09-30); `hl/xyz` by `xyz_holdout` (2026-07-01 to 2026-11-06). These
modules were found by grep and **not read one by one** in this PR. So each one's row is "not classified". Many are studies with their
own development cut, and some only name the folder in a data catalog. A wrong clip would silently change a registered design, so
none was changed blind. They are allowlisted so that a NEW reader fails the scan.

| file:line | folder | note |
|---|---|---|
| `apex/bayes_nonc.py`:16 | hl/xyz | not classified |
| `apex/cap_study.py`:71 | hl/d1 | also in B (own `open_once`) |
| `apex/carry_sameday_and_glide_study.py`:1240 | hl/d1 | also in B |
| `apex/crypto_book_binance_rerank.py`:1114 | hl/d1 | not classified |
| `apex/data/events.py`:91 | hl/xyz | not classified |
| `apex/data_contracts.py`:187 | hl/d1 | data contract; names the folder |
| `apex/detective_file_h1_h16_engine.py`:672 | hl/xyz | not classified |
| `apex/fade_cross_only.py`:13 | hl/xyz | registered fade study (`docs/pending/fade_cross_only.md`) |
| `apex/features/frontier_feature_store.py`:155 | hl/d1 | uses the ambiguous frontier `SEALED_FROM` |
| `apex/fund/apex_grand_combined_main_stack.py`:29 | hl/d1, hl/xyz | not classified |
| `apex/fund/forward_books_universal_scorer.py`:1470 | hl/d1, hl/xyz | proxy panels for the 180 days before its cutoff; `data/live_hl` comes first |
| `apex/fund/lake_full_utilization_suite.py`:3017 | hl/d1 | also in A |
| `apex/fund/live_edge_paper_trader.py`:820 | hl/d1 | paper book; not classified |
| `apex/fund/live_paper_marathon_runner.py`:9 | hl/d1 | paper book; not classified |
| `apex/fund/market_regime_specialist_matrix.py`:2224 | hl/d1 | not classified |
| `apex/fund/omni_market_unified_stack.py`:2080 | hl/d1 | not classified |
| `apex/fund/unified_real_tape_stack.py`:65 | hl/d1, hl/xyz | not classified |
| `apex/futures_delist.py`:114 | hl/d1 | not classified |
| `apex/hl_angles.py`:264 | hl/d1 | HL cluster study |
| `apex/hl_cross.py`:91 | hl/d1, hl/xyz | HL cluster study |
| `apex/hl_search3.py`:62 | hl/d1 | HL cluster study |
| `apex/hl_tradable_kalman_statarb.py`:10 | hl/d1 | not classified |
| `apex/hl_xyz.py`:30 | hl/xyz | defines `xyz_holdout` (`DEV_END`, `HOLD_START`, `HOLD_END`) |
| `apex/holiday_calendars_global.py`:36 | hl/xyz | calendar; not classified |
| `apex/master_fund_compound_study.py`:2926 | hl/d1, hl/xyz | see below |
| `apex/max_profit_verticals_engine.py`:675 | hl/d1 | not classified |
| `apex/p14_hl_maker_residual_book.py`:10 | hl/d1 | also in A |
| `apex/sessions/session_desk.py`:344 | hl/xyz | also in C |
| `apex/shizu_plus_alpha_lab.py`:652 | hl/d1, hl/xyz | Wave 37-A lab (its source label is `hl_xyz_h4_dev`); not classified |
| `apex/strategies/builder_markets_super_engine.py`:3747 | hl/xyz | offline engine; not classified |
| `apex/strategies/hl_mm/data.py`:266 | hl/xyz | not classified |
| `apex/strategies/hl_mm/fees.py`:5 | hl/xyz | names the folder in a docstring |
| `apex/strategies/hlp_liquidation_oi_flow_alpha.py`:11 | hl/d1 | offline engine; not classified |
| `apex/strategies/l2_depth_maker_mm_super_engine.py`:3443 | hl/d1 | offline engine; not classified |
| `apex/strategies/meme_listing_unlock_alpha.py`:3290 | hl/d1 | offline engine; not classified |
| `apex/strategies/onchain_defi_vrp_events_engine.py`:3380 | hl/d1 | offline engine; not classified |
| `apex/xyz_mm.py`:12 | hl/xyz | cluster 274 study |
| `apex/xyz_orb.py`:34 | hl/xyz | not classified |

`apex/master_fund_compound_study.py` needs an owner decision:
- `load_local_crypto_compound_panel` and `load_local_xyz_weekend_panel` feed the cherry-pick allocator's crypto calendar and xyz
  weekend panel through 2026-09-30.
- It is a study in its own right, with `DEV_END = 2025-11-10` and an out-of-sample span `OOS_END = 2026-09-30` (lines 92-96).
- That span overlaps `hl_native_holdout`, `binance_858_holdout` and `xyz_holdout`, and there is no opening record for it.
- Clipping it changes the study's own registered design. Until the owner decides, the allocator's crypto and xyz-weekend inputs still
  reach those dates through this loader.

### E. Not scanned

The `funding/hyperliquid_*` (73 modules), `funding/binance_*` and `universe` (203 modules, mostly unrelated uses of the word) prefixes
are not in the scan. Their name tokens are too generic for a reliable source scan. The next step is a runtime check: call
`assert_no_holdout_rows` inside the shared loaders (`apex/data/loaders.py`, `apex/broad.py`).
