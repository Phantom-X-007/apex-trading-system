# W62 F6 / W63: sealed-holdout readers not yet behind `apex/holdout_guard.py`

This is a proposal for the owner. It sits in `docs/pending/` and changes no protected file.

## What the guard is
- `apex/holdout_guard.py` holds a registry of sealed holdout DATE windows (`SEALED_WINDOWS`). Each window names the data folders it
  covers, its first and last day (both inclusive) and its source.
- `guard_frame` / `assert_no_holdout_rows` raise unless an `open_once` record exists for that window and purpose. `guard_read(df,
  purpose, path)` does the same for a frame just read from a file (the dataset is taken from the path, also when the lake is a copy in
  a folder not called `data`). `clip_to_development` is what a reader that is not a registered study does instead.
- `apex/validation/holdout.open_once(..., windows=(...))` records which windows an opening covers.

## Registered windows

| window | data folders | dates | source |
|---|---|---|---|
| `lab_y2026` | `lab/y2026`, `lab/y2026_ext` | 2026-01-01 to the end of the folder | HL_EDGE rebalance_clock "The holdout, locked. 2026 (data/lab/y2026 ...)"; each lab study's "held: data/lab/y2026 (2026-01..10)"; `strat_lab.WARM`; GROUND_TRUTH §3 |
| `hl_native_holdout` | `hl/d1`, `funding/hyperliquid_*` | 2025-07-01 to 2026-09-30 | HL_EDGE cluster 38 (holdout 2025-07-01 to 2026-04-03), later HL clusters (holdout 2025-07-01 to 2026-09-30); `hl_edge.HOLDOUT_START`/`BULK_END`. The end is open (see below) |
| `binance_858_holdout` | `universe`, `funding/binance_*` | 2025-01-01 to 2026-09-30 | HL_EDGE "858 Binance perps ... holdout 2025-01-01 to 2026-09-30" (`apex/broad.py` data/universe); GROUND_TRUTH §5 |
| `xyz_holdout` | `hl/xyz` | 2026-07-01 to 2026-11-06 | `apex/hl_xyz.py:33`; GROUND_TRUTH §5 |

## The three windows that were unclear

- **Resolved: HL_EDGE 141 (`shock_cross_section`).** HL_EDGE §141 registers "The holdout (2024-01-01 to the end of `data/lab/y2026`,
  `data/lab/build` and `y2026`, opened once)" and "Holdout data (clarification). `data/lab/build` and `data/lab/y2026` joined per coin;
  the period ends at their last bar". So it is one registration's holdout, not a dataset's. `data/lab/build` is the development set of
  every other lab study, so it is never a firm-wide window. It is listed in `REGISTRATION_SCOPED_HOLDOUTS`. `shock_cross`'s own opened
  marker (`reports/shock_cross_holdout_opened.txt`) guards it, and its y2026 part is also `lab_y2026`.
- **Owner: frontier `SEALED_FROM = 2026-09-01`** (`apex/frontiers/common.py:39`, `apex/features/frontier_feature_store.py:74`,
  `apex/missed_frontiers_f01_f08_engine.py:63`, `apex/data_catalog.py:411`).
  - The only text that states it is the pending proposal `docs/pending/WAVE40B_EIGHT_FRONTIERS_F01_F08_PROPOSAL.md:31`. F02 and F04
    study to 2026-08-31 on `data/m1`, `data/depth` and the BTC/ETH H1 files; "2026-09-01 onward ... never read".
  - HL_EDGE has no registration for it, and no end day is stated.
  - The "sealed 2026-09-01..2026-11-22" seen for the Shizu lab is only in an archived handoff
    (`docs/archive/AGENT_HANDOFF_2026-11-12_to_25.md:1185`).
  - The owner decides: register `m1`/`depth`/`hourly` from 2026-09-01 with an end day, or treat the cut as each study's own design
    choice.
- **Owner: `hl_native_holdout` end.** The registrations do not agree on one end date:
  - HL_EDGE:50 and :185 (clusters 38 and 47-49) end at 2026-04-03.
  - :1026, :1105, :3850 and :5849 end at 2026-09-30.
  - :3257 (cluster 269 `hl_inflow`) ends at 2026-10-31.
  - :323 (cluster 52 `hype_flow`) is open: "Holdout 2025-07-01 to the latest close".

  So the union is open-ended, not 2026-09-30 as the W62 note said. The window keeps 2026-09-30. Extending it would seal the `hl/d1` rows
  after 2026-09-30 that `max_profit_cherry_pick_allocator` reads for PAXG and change that allocator's numbers. The owner picks the end,
  or splits the window per cluster.

## Converted

<!-- allowlist: CONVERTED -->
Each read goes through `holdout_guard` now. W63 added only assertion-only guards, at the read choke point that already cut each study
to its registered development window. That cut sits before every window, so no output changes. A cut later moved into a window raises
`HoldoutGuardError` instead of reading it. **9** modules are behind the guard.

| file | how |
|---|---|
| `apex/fund/master_fund_ab_v2_upgrade.py` | W62: `clip_to_development` on hl/d1 and both funding sets |
| `apex/max_profit_cherry_pick_allocator.py` | W62: no y2026 read; clips hl/xyz and hl/d1/PAXG |
| `apex/features/frontier_feature_store.py` | `guard_read` in `_read_parquet_pre_holdout` (cut 2024-12-31 / 2025-06-30 / 2026-06-30); its hl/d1 row only counts files |
| `apex/hl_tradable_kalman_statarb.py` | `guard_read` on each hl/d1 close series, cut at `DEV_END` 2025-06-30 |
| `apex/p14_hl_maker_residual_book.py` | `guard_read` in `_read_parquet_pre_holdout` (both time forms), cut 2024-12-31 |
| `apex/p02_intraday_1h_grid_lab.py` | `guard_read` in both choke points (parquet and archive zip), cut 2024-12-31 |
| `apex/coupled_alpha_discovery_lab.py` | `guard_read` in `_read_pre_holdout` (new `purpose` argument, the caller's name), cut 2024-12-31 |
| `apex/p05_unified_event_book.py` | `guard_read` in `_read_table_pre_holdout`; its `_read_pre_holdout` calls pass `purpose="p05_unified_event_book"` |
| `apex/hl_xyz.py` | the study that defines `xyz_holdout`: both `open_once` calls record `windows=("xyz_holdout",)`, and the development slice is guarded |

## Classified: not holdout readers

<!-- allowlist: NOT_A_READER -->
These name a sealed folder but read no sealed row. **15** modules read no sealed row.

| file | why |
|---|---|
| `apex/app_stance_auditor.py` | prose |
| `apex/idea_generator_guard.py` | prose and signature tokens |
| `apex/research_jobs.py` | a job comment; protected runner file |
| `apex/sessions/s3_selection.py` | `FORBIDDEN_PERIODS = ("y2026",)` |
| `apex/cost_rejected_maker_reread.py` | refuses period `y2026` by name |
| `apex/sweep_14c_closure_engine.py` | refuses `y2026` (development only) |
| `apex/bayes_fresh2.py` | globs the coin NAMES in `lab/y2026` to exclude them; reads no rows |
| `apex/fund/lake_full_utilization_suite.py` | `FORBIDDEN_PATH_PARTS`; `hl/d1` file names only (`_discover_hl_tradable_set`); every read cut at 2024-12-31 |
| `apex/data_contracts.py` | the contract row for `data/hl/d1/*.parquet` |
| `apex/futures_delist.py` | `hl/d1` file names only (which coins HL lists) |
| `apex/strategies/hl_mm/fees.py` | docstring |
| `apex/strategies/hl_mm/data.py` | growth-mode flags from `hl/xyz/universe.json` (venue metadata, no dated rows) |
| `apex/holiday_calendars_global.py` | docstring; a market list verified against `universe.json` |
| `apex/xyz_mm.py` | growth-mode names from `hl/xyz/universe.json`; its rows come from the tape |
| `apex/detective_file_h1_h16_engine.py` | `_ARCHIVES` checks that `hl/xyz` exists; no read |

## Classified: forward or live by design

<!-- allowlist: FORWARD_BY_DESIGN -->
These read the recent rows of a sealed folder as the input of a forward book or a data pipeline, never to score a registered
holdout. **4** are forward or live by design.

| file | why |
|---|---|
| `apex/fund/live_edge_paper_trader.py` | forward paper book: evaluates today's strictly closed daily bars (`data/hl/live/d1` over `data/hl/d1`) for indicator lookback |
| `apex/fund/live_paper_marathon_runner.py` | forward paper marathon. `run_marathon_backfill` defaults to 60 days before `as_of`, and no caller in the repo passes `backfill_days=None`. Caveat for the owner: `backfill_days=None`, or a CLI `--backfill-days` reaching back past 2026-09-30, replays rows inside `hl_native_holdout` |
| `apex/data/events.py` | data pipeline: `xyz_tickers` reads `universe.json` names, and `download_stocks` checks perp closes against Yahoo before it keeps a stock file |
| `apex/xyz_orb.py` | "scored forward only" from `DEFINED_FROM`; xyz funding is charged on the forward sessions it scores; `replay` is "never evidence" |

## Remaining: y2026 readers (owner decision per registration)

<!-- allowlist: Y2026_REMAINING -->
Counts: **25** y2026 modules and **22** hl/d1-or-hl/xyz modules remain (**47** rows, **44** distinct files).

| file | why it was not converted |
|---|---|
| `apex/buy_the_breakers.py` | own opening (`reports/buy_the_breakers_holdout_opened.txt`); its jsonl record is mapped to `lab_y2026` in `LEGACY_RECORD_WINDOWS` |
| `apex/cap_study.py` | own `open_once` (`reports/cap_study_holdouts_opened.txt`); also reads hl/d1 |
| `apex/carry_sameday_and_glide_study.py` | own opened marker (`carry_sameday_and_glide_holdout_opened.txt`); also reads hl/d1 |
| `apex/shock_cross.py` | own opened marker (`reports/shock_cross_holdout_opened.txt`); its holdout is registration-scoped (above) |
| `apex/vol_band_matched.py` | own `open_once` (`reports/vol_band_matched_holdouts_opened.txt`) |
| `apex/band_sizing.py` | unguarded study |
| `apex/bayes_band_audit.py` | unguarded study |
| `apex/bayes_v2.py` | unguarded study |
| `apex/bot_rules.py` | unguarded study |
| `apex/cascade_fade.py` | unguarded study |
| `apex/chassis_lab.py` | unguarded study |
| `apex/hour_season.py` | unguarded study |
| `apex/lead_lag.py` | unguarded study |
| `apex/lead_lag_maker_study.py` | unguarded study |
| `apex/meta_alloc.py` | unguarded study |
| `apex/oi_div.py` | unguarded study |
| `apex/pairs_arb.py` | unguarded study |
| `apex/regime_gate.py` | unguarded study |
| `apex/round_numbers_maker_study.py` | unguarded study |
| `apex/sessions/session_desk.py` | y2026 bars passed in by the caller, reported as "diagnostic, previously opened"; also reads hl/xyz |
| `apex/strat_lab.py` | the shared `WARM` loader; the natural single choke point once purposes are named |
| `apex/stress_committee.py` | unguarded study |
| `apex/throne_lab.py` | unguarded study |
| `apex/trend_spread.py` | unguarded study |
| `apex/vol_band.py` | unguarded study |

What the owner decides here:
- **The five with their own opening** need `windows=("lab_y2026",)` on their `open_once` calls and `guard_frame` on the y2026 frames.
  That is mechanical once each study's window is confirmed. Only `buy_the_breakers` has a jsonl record today. Guarding the others now
  would make their re-runs refuse, because they have no window-named record. `cap_study` and `carry_sameday_and_glide_study` also read
  `hl/d1` inside `hl_native_holdout`, so their window set is not only `lab_y2026`.
- **The twenty studies** read `data/lab/y2026` as the holdout of their own cluster, usually through `strat_lab.load_scored`.
  GROUND_TRUTH §5 lists them as "not yet behind any refusing guard". Each needs one owner decision per cluster: name the registration,
  then either map its past opening with evidence or retire the re-run path. Adding `open_once` now would count as a second opening.
  Guarding `strat_lab`'s shared loader would make every one of them refuse at once, including their fixture tests.

## Remaining: hl/d1 and hl/xyz readers (owner decision per module)

<!-- allowlist: HL_REMAINING -->
`hl/d1` is sealed by `hl_native_holdout` (2025-07-01 to 2026-09-30), `hl/xyz` by `xyz_holdout` (2026-07-01 to 2026-11-06). Each of
these was read in W63. None has a development cut before the window, so guarding it would either change a registered design or change
the numbers an unregistered engine reports. Neither is mechanical.

| file | folder | why it was not converted |
|---|---|---|
| `apex/bayes_nonc.py` | hl/xyz | cluster 233 (registered 2026-11-08) scores xyz 2026-01-01..2026-11-07 with `data/hl/xyz/funding`; its own window overlaps `xyz_holdout` |
| `apex/cap_study.py` | hl/d1 | also in the y2026 list (own `open_once`) |
| `apex/carry_sameday_and_glide_study.py` | hl/d1 | also in the y2026 list |
| `apex/crypto_book_binance_rerank.py` | hl/d1 | pending registration (`docs/pending/crypto_book_binance_rank.md`); its reported panel runs 2023-12-31..2026-09-30 through both HL and Binance windows with no opening record |
| `apex/fade_cross_only.py` | hl/xyz | registered fade study (`docs/pending/fade_cross_only.md`); reads bars through `hl_xyz.load`, with its own opened marker |
| `apex/fund/apex_grand_combined_main_stack.py` | hl/d1, hl/xyz | multi-year stack over `hl/d1` + `hl/live/d1` to today; no registered window |
| `apex/fund/forward_books_universal_scorer.py` | hl/d1, hl/xyz | forward scorer, but its proxy panels for the 180 days before the cutoff read sealed rows |
| `apex/fund/market_regime_specialist_matrix.py` | hl/d1 | multi-year panel from 2024-01-01 to today; no registered window |
| `apex/fund/omni_market_unified_stack.py` | hl/d1 | multi-year stack (BTC regime series); no registered window |
| `apex/fund/unified_real_tape_stack.py` | hl/d1, hl/xyz | multi-year panel from 2023-06-15; no registered window |
| `apex/hl_angles.py` | hl/d1 | HL cluster study; the holdout read is its registered design |
| `apex/hl_cross.py` | hl/d1, hl/xyz | HL cluster study |
| `apex/hl_search3.py` | hl/d1 | HL cluster study; GROUND_TRUTH §5 "keeps no record" |
| `apex/master_fund_compound_study.py` | hl/d1, hl/xyz | see below |
| `apex/max_profit_verticals_engine.py` | hl/d1 | Wave 35-B study; reads `hl/d1/PAXG` up to `now` |
| `apex/sessions/session_desk.py` | hl/xyz | also in the y2026 list |
| `apex/shizu_plus_alpha_lab.py` | hl/d1, hl/xyz | Wave 37-A lab: development to 2026-08-31 (`SEALED_START` 2026-09-01), which lies inside `hl_native_holdout`; depends on the frontier question above |
| `apex/strategies/builder_markets_super_engine.py` | hl/xyz | offline engine; real-data loader reads full history |
| `apex/strategies/hlp_liquidation_oi_flow_alpha.py` | hl/d1 | offline engine; real-data loader reads full history |
| `apex/strategies/l2_depth_maker_mm_super_engine.py` | hl/d1 | offline engine; real-data loader reads full history |
| `apex/strategies/meme_listing_unlock_alpha.py` | hl/d1 | offline engine; real-data loader reads full history |
| `apex/strategies/onchain_defi_vrp_events_engine.py` | hl/d1 | offline engine; real-data loader reads full history |

What the owner decides here:
- **Multi-year stacks and offline engines** have no registered window (the four `fund/*` stacks, `max_profit_verticals_engine`
  and the five `strategies/*` loaders). There are two options:
  - Clip them at 2025-06-30, as W62 did for `master_fund_ab_v2_upgrade`. This changes what they report. A clip that only drops the
    window rows leaves a 15-month gap in their series.
  - Accept them as unregistered descriptive panels that are never holdout evidence.
- **Registered studies** (`bayes_nonc`, `crypto_book_binance_rerank`, `fade_cross_only`, `hl_angles`, `hl_cross`, `hl_search3`,
  `shizu_plus_alpha_lab`) read their holdout or their own window as designed. Each needs its opening mapped with evidence. Cluster 233's
  overlap with `xyz_holdout` also needs a ruling: is `xyz_holdout` sealed for every study, or only for `hl_xyz`'s registrations?
- **`apex/master_fund_compound_study.py`.**
  - `load_local_crypto_compound_panel` and `load_local_xyz_weekend_panel` feed the cherry-pick allocator's crypto calendar and xyz
    weekend panel through 2026-09-30.
  - It is a study in its own right, with `DEV_END = 2025-11-10` and an out-of-sample span `OOS_END = 2026-09-30` (lines 92-96).
  - That span overlaps `hl_native_holdout`, `binance_858_holdout` and `xyz_holdout`, and there is no opening record for it.
  - Clipping it changes the study's own registered design. Until the owner decides, the allocator's crypto and xyz-weekend inputs
    still reach those dates through this loader.

<!-- allowlist: END -->
## Not scanned, and why the shared loaders stay unguarded

The `funding/hyperliquid_*`, `funding/binance_*` and `universe` prefixes are not in the source scan. Their name tokens are too generic.
W62 proposed calling `assert_no_holdout_rows` inside the shared loaders. W63 read them, and that is not safe:
- `apex/broad.load_universe` (data/universe) is also the input of registered studies that open the Binance holdout under their own
  guard (`absorb_gate`, `dispersion_rev`, `open_holdout=`).
- It is also the input of the forward data pipelines `apex/data/hourly.py`, `apex/data/depth.py` and `apex/data/notices.py`. These pick
  today's eligible coins from the latest rows.
- A guard inside it would refuse all of them.

`apex/data/loaders.py` reads none of these folders.

The funding readers have no single loader. Where a module has its own read choke point, the guard went there instead: the frontier,
p02, p05, p14 and coupled labs above check `funding/*` rows by date.
