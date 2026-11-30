# Wave 40-G: closing the section 14C Top-10, the S20 control fix and the trial-count lockstep (pure Lane A)

- **Status:** research and reporting only. `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `viewer_safe: True`. No order, key, network call or wall-clock read in a core function; no `apex.live` import; no write to `docs/HL_EDGE.md`, `apex/trials.py`, any state file, or `reports/statarb_band_holdouts_opened.txt`.
- **Code:** `apex/sweep_14c_closure_engine.py` (new, schema `apex.sweep_14c_closure.v1`), `apex/statarb_band.py` (S20), `apex/live_edge_validator.py` and `apex/tuesday_strategy_certifier.py` (lockstep). **Tests:** `tests/test_wave40g_sweep_14c_closure.py` (82 tests).
- **Source:** `docs/APEX_MASTER_STRATEGY.md` section 14C "Top 10 from the sweep" and the owner decisions recorded 2026-11-28; `docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md`.
- **Trial count:** `REGISTRY_TRIALS = 320` is unchanged and **not touched here**. The main agent decides whether cascade_follow (section 3) raises it: it is the `O2a`/`O2b` pair already proposed in `docs/pending/liq_cascade_o2_o4.md`.
- **Holdouts:** none opened. The two replays read `data/lab/build` (2024-01..2025-12) and `data/lab/test` (2020-01..2023-12) only. `data/lab/y2026` is never read, and the function refuses it by name. Every holdout the repo had already opened (`buy_the_breakers`, `roc_reset`, `statarb_band`) stays as it was recorded.

## 0. What this wave found already done, and what it added

The brief asked for "every remaining open Lane A item". Reading the repo first (HEAD `926060b6`) showed several were no longer open. This page says which, so nothing is claimed twice.

| 14C item | State on entry | What Wave 40-G did |
|---|---|---|
| #3 fade size ramp | **Already live.** PR #292 (Lane B) put the owner's ramp in `apex/live/stack_exec.py`, default step 1 (25 %) from Sunday 2026-11-29. | A pure Decimal twin that replays the owner's table from the forward record, plus a read-only proof (by `ast`, nothing imported) that the Lane B constants still equal the table. It changes nothing. |
| #6 cascade_follow | `cascade_fade` (C244) failed; the O2/O4 live-map engines exist (`apex/liq_desk`), but no replay of the inverse on history. | The causal follow rule, a lookahead-shuffle proof with a negative control, and a development replay. **Result: fails** (section 3). |
| #7 maker-only re-runs | `lead_lag` had a fee-only re-run (fails). `hour_season` had none. Neither had a fill model. | One bar-level post-only kernel, both rules on it, reproduction of the recorded taker numbers. **Both fail** (section 4). |
| #9 VENUE re-triage | Prose table in `docs/VENUE_AND_COST_RETRIAGE_2026-11-29.md`. | The same routing as a machine-read table over `docs/idea_triage.csv`; fail closed on an unrouted family (section 5). |
| #10a rotation_calm | Spot identity pin built in `hl_shadow.py` (PR #296); stored days not restated. | A pure two-snapshot identity guard and a forensic read of the stored series. **The series is still poisoned** (section 6). |
| #10b S20 | **Mostly fixed in #296** (controls passed to the holdout, windowed trade count, `controls_run`, refusal at `controls < 1`). | Closed the residual: an unrun control still read as `control_mean = 0.0`, which passes `control_mean <= 0` (section 1). |
| trial lockstep | `tests/test_trial_count_lockstep.py` failed: two literals `= 320`. | Both follow `apex/trials.py` (section 2). The test passes. |
| #1, #2, #4, #5, #8, V1 | Built or measured earlier. | Scoreboard rows with their evidence, no new claim (section 7). |

## 1. Section 14C #10b: S20 (`apex/statarb_band.py`)

**The recorded bug.** `reports/statarb_band_20261121T011321Z.json`: development Sharpe 0.82, holdout Sharpe -2.33, and the holdout was judged with `controls = 0`. Its holdout record has no `controls_run` and `control_mean = 0.0`: the zero was a default, not a measurement.

**What #296 had fixed.** `judge` runs the random-side controls for any window it is called on and reports `controls_run` and `control_seed`; `trades_in(w, a, b)` counts the window, not the panel; `run(open_holdout=True)` raises before writing the once-only marker if `controls < 1`.

**What was still open.** With `controls == 0`, `judge` still returned `control_mean = 0.0`. `passes_neutral` reads `control_mean <= 0`, so **a development run with no control passed its neutral bar**, and `passes_hold` never looked at the control at all. A report whose controls never ran could pass.

**The fix** (all in `apex/statarb_band.py`, no test file edited):

- `judge`: a control that did not run is `NaN` (`control_mean`, `control_sd`, `control_best`), never `0.0`.
- `controls_read(m)`: the control is a finite number. `passes_dev` and `passes_hold` both require it, so neither bar passes on an unread control. A real `0.0` still passes `<= 0` (tested).
- `legacy_controls_never_ran(period)`: true for a judged period with no `controls_run` (or 0), which is how the 2026-11-21 holdout reading is recognised.
- `audit_control_symmetry(out)`: both judged windows ran at least one control, the same count, the same seed. `run()` now writes it as `out["controls_symmetry"]`.

**Verified.** The same 3 controls run on a development window and a holdout-dated window of a synthetic panel (no real holdout read); the zero-control run is `NaN` and fails both bars; `run(open_holdout=True, controls=0)` raises and the marker file is not created; the existing `tests/test_statarb_band.py` (7) and `tests/test_trackf_bugs_leadlag_archives.py` pass unchanged.

**What stays true.** The 2026-11-21 holdout reading cannot be given its controls without opening the holdout a second time, which the once-only marker forbids and this wave does not do. `reports/statarb_band_holdouts_opened.txt` is read for existence and never written (its bytes and mtime are asserted unchanged). The reading stays what it was recorded as, `FAILS HOLDOUT` (`final_verdict(True, holdout)`; the file's own `verdict` string still says `PASSES DEVELOPMENT`, the S08 mislabel, which the audit reports as `legacy_recorded_verdict` beside `legacy_verdict_recomputed = FAILS HOLDOUT`). `statarb_band` stays parked, as 14C says.

## 2. `tests/test_trial_count_lockstep.py`

The test failed on `apex/live_edge_validator.py:112 DEFAULT_REGISTRY_TRIALS = 320` and `apex/tuesday_strategy_certifier.py:61 REGISTRY_TRIALS_REF = 320`.

**Deviation from the brief, and why.** The brief asked for `from apex.trials import REGISTRY_TRIALS`. Two existing tests forbid exactly that import in these two modules (`tests/test_live_edge_validator.py::test_pure_stdlib_zero_live_or_network_or_clock_imports` and `tests/test_tuesday_strategy_certifier.py::test_pure_stdlib_zero_live_trials_network_or_clock_imports`; `apex`, `apex.trials` and `apex.live` are in their forbidden sets), and the brief also required those tests to keep passing. Both cannot hold, and those test files are not in this wave's owned files. So each module reads the constant from `apex/trials.py` with stdlib `ast` (`_registry_trials_from_source`): one source of truth, no import, no literal. It fails closed: a missing file, a non-literal, a bool, a non-positive or non-int value raises instead of falling back to a stale number (tested with a faked `trials.py`). `tests/test_trial_count_lockstep.py` (3) passes with the two modules' 328 other tests.

Heads-up for the next owner-approved bump of `REGISTRY_TRIALS`: `tests/test_live_edge_validator.py:72` and `tests/test_tuesday_strategy_certifier.py:110` also assert `== 320` literally; they will need the same bump as `tests/test_evidence_laneD.py`.

## 3. Section 14C #6: `cascade_follow` (O2, the inverse of C244)

### 3.1 Rule (fixed before the full run; one variant, no grid, nothing re-picked)

C244 (`apex/cascade_fade.py`, `reports/cascade_fade_244.json`) faded these events: its chosen fade (z 4, m 3, H 24) **passed on test (Sharpe 1.48, +172 bp a trade) and failed on y2026 (0.00)**; its squeeze side (sell after an up-squeeze) lost gross on both (test -71 bp, y2026 -116 bp) and failed both. Overall C244 failed. This rule keeps C244's event and costs and takes the opposite side, with a shorter hold, per coin on 1-hour bars `i` (Binance USD-M perp):

- `r_i = close_i / close_{i-1} - 1`; `sd_i`, `med_i` = std of `r` and median volume over the previous 720 bars (`min_periods` 360, shifted one bar, so bar `i` is excluded).
- **follow_down:** `r_i < -z sd_i`, `volume_i > m med_i`, last funding print at the bar's close `> 0` and at most 9 h old (longs crowded) → **short** at bar `i+1`'s open.
- **follow_up:** `r_i > +z sd_i`, volume spike, last print `< 0` → **long** at bar `i+1`'s open.
- `z = 3`, `m = 3`, hold `H = 6` bars, stop `2 x (high_i - low_i)` from the entry (filled at the stop, or the open if it gaps through), else out at the close of the 6th bar held. One position per coin. Cost `4.5 bp` a side + `10 bp` entry slippage = `19 bp` a round trip, plus funding as paid. Book: 1/N of capital per coin, daily Sharpe over every day, `x sqrt(365)`.
- **O4 veto (bar proxy).** The event bar is vetoed when its close has already recovered `>= 60 %` of its own range from the extreme (`(close-low)/(high-low) >= 0.6` for a down cascade, mirrored for up), or has no range. A single print that reverts inside its hour is the oracle-push signature (Mango/JELLY), not a cascade still running. The venue-side radar stays `apex.liq_desk.evaluate_o4_manipulation_radar`; history holds no oracle-source states, so this is a stand-in, labelled as one.
- **Magnet.** `next_magnet(side, mark, clusters)` returns the nearest cluster ahead of the cascade (below the mark for a down cascade) within `8 %` and of at least `$250,000`, in exact Decimal (nearest, then larger notional, then lower price; a bool, NaN, non-positive price or negative notional raises). `follow_decision` allows a reduction first, always, then needs an event, no O4 veto and a magnet. **History holds no liquidation map, so the replay runs without the magnet (`magnet_in_replay: false`)**: the replay measures the event-continuation half only; the magnet half is forward-only.
- **Pass bar (development, C244's two bars):** Sharpe `>= 0.5` on build and `>= 0.75` on test, `>= 30` events, and above the 95th percentile of random-hour controls (same count of entries per coin, same side, exit, costs and funding; 100 draws; run only for a side whose Sharpe already clears its bar). **A development pass is never a promotion**: it is judged only on its registered holdout and the forward record.

### 3.2 Causal proof (`prefix_sha256`, lookahead shuffle)

`causality_proof` hashes every decision at a bar opening before the cut, then re-orders the future (bars from the cut, funding after it), re-scales its prices by a random walk and its volume by a random factor (so an order-free whole-sample statistic changes too), and hashes again. Real `data/lab/test`, 14 coins, cut `2023-08-01`:

| check | value |
|---|---|
| decisions before the cut | 3,249 |
| `prefix_sha256` | `4e0df182f9f0006fb94d7e3a513292c76eb07563f2574d3077bb8173b21b331c` |
| after the future shuffle | `4e0df182f9f0006fb94d7e3a513292c76eb07563f2574d3077bb8173b21b331c` (**equal**) |
| the shuffle changed the future's decisions | yes (the equality is not an artifact of a shuffle that touched nothing) |
| negative control (perfect-foresight rule: shorts a bar the next 24 take down 5 %) | prefix hash `d8048dd7...d7c3` becomes `4b9dc194...faa2`: **the proof detects the leak** |

### 3.3 Result (real data, development only, as measured)

Build = 2024-01..2025-12, 31 coins; test = 2020-01..2023-12, 14 coins.

| side | period | trades | Sharpe | bar | net bp / event | gross bp / event | t | clears bar | beats control p95 |
|---|---|---|---|---|---|---|---|---|---|
| follow_down (short) | build | 1,604 | -0.06 | 0.50 | -2.7 | +15.8 | -0.25 | no | not run |
| follow_down | test | 2,311 | **-1.54** | 0.75 | -54.0 | **-36.0** | -5.70 | no | not run |
| follow_up (long) | build | 480 | **+1.41** | 0.50 | +71.8 | +89.5 | +4.03 | yes | yes (p95 -0.115) |
| follow_up | test | 723 | +0.01 | 0.75 | +0.6 | +17.8 | +0.03 | no | not run |

**Verdict: FAIL development** (a side must pass both periods; neither does).

How to read it, without flattering it:

- **follow_down loses outright on test (gross -36 bp a trade before any cost).** On 2020-23 a down cascade **reverted**, it did not continue: that is the same fact as C244's fade passing on test, seen from the other side. The "cascades continue" premise behind O2 is therefore not supported by this history for down cascades; it rests on y2026 (already read by C244, so not fresh) and on the liquidation-map hypothesis, which only a live map can test. No cost route helps a negative gross.
- **follow_up looks strong on build only** (Sharpe 1.41, t 4.0, beats its control) and is **flat on 2020-23** (Sharpe 0.01, +0.6 bp a trade). One period of two is not a pass. It is the only side with a prior: C244's squeeze side lost gross on test and on y2026, so its mirror was the one to look at, and that is a choice made after seeing a result. Both periods are data C244 had already read, so even a double pass here could only be a licence to register the forward test.
- The O4 veto removed **0.3 % to 2.7 % of the bar-level signals** (down side 1,909 to 1,857 on build and 2,725 to 2,651 on test; up side 583 to 581 and 901 to 890). The `events` column is executed trades, fewer than signals because a coin holds one position at a time. The veto is a rarely binding stand-in; whether it helped is not claimed and it is not tuned.
- Honesty on order: a 6-coin, 2020-21 smoke run of the replay was looked at while debugging (Sharpe -2.45 down, +0.54 up). No parameter changed after it; the full run above used the values in 3.1, which were in the code before either run.

**Path forward (unchanged by this result).** The follow-up side is the only thing worth a registered, forward-only look, with the magnet half and the real O4 radar on live maps, as `docs/pending/liq_cascade_o2_o4.md` already specifies. It is not promoted.

## 4. Section 14C #7: maker-only re-runs of `hour_season` (241) and `lead_lag` (C243)

### 4.1 Model

The fee-only bound (`apex/lead_lag_maker_study.py`) changes the cost and keeps every fill at the open. The kernel `maker_kernel` changes the fill. On 1-hour bars `O, H, L, C`, a held target `W` and half-spread `s`:

- each bar's open posts the change from the position held `X` to the target `w`, split into an **exit part** (`q_exit`, toward flat or a smaller same-side size) and an **open part** (`q_open = (w - X) - q_exit`);
- a **buy** rests at `O (1 - s)` and fills only on a **strict trade-through** (`L < level`); a **sell** at `O (1 + s)` fills only if `H > level`. A touch is a queue position, not a fill. The fill price is the level;
- an unfilled **entry** is cancelled for that bar (re-posted next bar if the target holds); an unfilled **exit** is a **forced taker exit at the bar's close** at the taker fee, so a post-only exit never leaves a position open;
- bar P&L = `X' R - q_exit d_exit - q_open d_open - fees - X' F`, with `X'` the position after the bar's trades, `R` the open-to-open return, `d` the fill price against the open (`level/O - 1`, or `C/O - 1` for a forced exit), `F` the funding charged at the settlement ending the bar;
- fees: maker `1.5 bp` on a passive fill (a rebate is a negative number), taker `4.5 bp` on a forced exit (`docs/GROUND_TRUTH.md` section 1.1, base tier; per-tier schedules are not in the repo);
- `fill = "certain"` fills every order at the open: with fee 0, 1.5 and 4.5 it is the gross, **fee-only upper bound** and taker books. The queue model is never allowed to beat that bound by construction alone (the bound is a real upper bound on any maker book; tested).

Adverse selection is measured, not assumed: the mean bar-close markout of the orders that filled against the mean of all posted orders at the same reference open, in bp (positive: the filled orders did worse than the average posted one).

### 4.2 Reproduction (the proof the kernel is the same book)

`maker_kernel` with `fill="certain"` reproduces `hour_season.Prepared.run` to `1e-13` per day on synthetic and real panels (`reproduces_hour_season: true`) and `lead_lag_maker_study.daily` (funding included, booked on the settlement stamp's own day: the 00:00 settlement is the only difference from hour_season's convention). Real-data taker Sharpe on `test` matches the recorded reports: hour_season basket **-1.170**, BTC **-1.971**, ETH **-0.186** (`reports/hour_season_241_autopsy_dev.json`); lead_lag gross **+0.546** (C243 +0.565 before funding) and taker **-0.007**; fee-only maker **+0.361** (`lead_lag_maker_c243`: +0.36).

### 4.3 Result (`data/lab/test`, 2020-23, judged; Sharpe by scenario)

| rule | gross (no fee) | taker 4.5 bp | maker fee-only bound (1.5 bp, certain fills) | **maker queue (1.5 bp)** | maker queue, zero fee | queue fills / forced exits / adverse selection | bar |
|---|---|---|---|---|---|---|---|
| hour_season basket (hour 22) | +0.95 | -1.17 | +0.24 | **-0.75** | -0.09 | 95.9 % / 3.1 % / +3.0 bp | 0.75 |
| hour_season BTC (17, 21, 22) | +1.04 | -1.97 | +0.04 | **-0.64** | +0.32 | 96.1 % / 3.2 % / +1.9 bp | 0.75 |
| hour_season ETH (21, 22) | +1.20 | -0.19 | +0.74 | **-0.01** | +0.42 | 95.3 % / 3.7 % / +3.0 bp | 0.75 |
| lead_lag (k 3, H 6) | +0.55 | -0.01 | +0.36 | **+0.14** | +0.33 | 98.3 % / 1.7 % / +3.1 bp | 0.75 |

Half-spread sensitivity of the queue Sharpe at 0 / 1 / 2 / 4 bp: basket -0.92 / -0.75 / -0.72 / -0.82; BTC -0.47 / -0.64 / -0.58 / -0.80; ETH +0.16 / -0.01 / +0.02 / +0.06; lead_lag +0.08 / +0.14 / +0.14 / +0.19. No setting reaches 0.75.

**Verdict: both rules FAIL at maker-only execution.** Reading it:

- The edge before cost is real and positive for every book (gross +0.55 to +1.20) and the taker fee is what turns it negative. That part of the 14C diagnosis holds.
- A perfect maker book (every order filling at the open at 1.5 bp) still only reaches +0.74 on ETH (a hair under the 0.75 bar) and +0.04 to +0.36 elsewhere. **No book clears the bar even in the upper bound.**
- With a trade-through fill model the book is **worse than the bound by 0.2 to 1.0 Sharpe**: fills are 95-98 %, but the orders that fill are 2-3 bp worse than the average order posted (adverse selection), against 1 bp of price improvement from resting at `s = 1 bp`. Cheaper fees buy less than the fills cost.
- The zero-fee scenario (a VIP or rebate tier; **not verified, not in the repo**) lifts BTC and ETH to +0.3 to +0.4: still under 0.75.
- Controls were not run: a book below its bar fails and 200 draws cannot change that (`control_draws: 0`).

The kernel is conservative in one place (strict trade-through, no touch fills) and generous in another (no partial fills, no queue loss within a traded-through bar, a half-spread of 1 bp on BTC/ETH). It is a bar-level estimate, not a tape study; the tape study the 14C notes mention stays gated on a fill-rate measurement from `hl_maker` / `tape_lab`, which this does not replace.

## 5. Section 14C #9: VENUE re-triage

`retriage_venue_families` reads `docs/idea_triage.csv` (98 families) and routes every `VENUE` row (**9 families, 25 names, 47 queued entries**: 9 rows plus 38 duplicates) through the table below. A family not in the table is `UNROUTED` and counts as blocked (tested). Routing only: no old result is re-scored with a looser bar.

| Family (entries) | Desk | Venue | Unblock class | External blocker still open |
|---|---|---|---|---|
| `product_yield_hedged` (10) | R2 | R1 rate map vs perp funding | UNBLOCKED (paper) | Binance Earn / Launchpool account for any traded leg |
| `stable_peg` (5) | I2 | HL spot USDT0/USDC | UNBLOCKED | none |
| `staked_discount` (1) | I2 | HyperEVM LSTs, read-only | UNBLOCKED | none |
| `cfd_triple_swap` (1) | MT5 demo | IC Markets demo | UNBLOCKED BY OWNER APPROVAL (2026-11-28) | a free IC Markets demo account, opened by the owner |
| `kimchi_arb_upbit` (13) | H13 | Upbit KRW vs Binance USDT | MEASUREMENT ONLY | Upbit KRW account and KRW settlement (legal and venue, the owner's) |
| `delist_basis_binance` (8) | H10 | Binance spot delist vs HL perp | MEASUREMENT ONLY | Binance spot + futures account (being opened) |
| `token_migration` (5) | H15 | Binance spot, swap contract | MEASUREMENT ONLY | Binance spot account for the traded form |
| `okx_binance_gap` (2) | H15 | OKX vs Binance | BLOCKED (external) | Tokyo VPS (OKX/Bybit DNS is sinkholed on this PC and never routed around), an OKX account |
| `binance_spot_basis` (2) | H15 | Binance spot vs perp | CLOSED (directional) | Bybit/OKX archives via the VPS for the `cross_venue` column |

Totals: **4 families / 17 entries unblocked** (3 outright + 1 by the 2026-11-28 approval), 3 / 26 measurement-only, 1 / 2 blocked on external infrastructure, 1 / 2 closed in their directional form. 6 desks: H10, H13, H15, I2, MT5 demo, R2.

## 6. Section 14C #10a: `rotation_calm` identity and forensic

### 6.1 The guard: `verify_spot_market_identity(prev_meta, curr_meta, *, prev_px, curr_px)`

Pure, no clock, no I/O, never raises on bad input (returns `ok: False`). It compares two `spotMeta` snapshots and blocks on: either meta malformed; a token removed, renamed, with a changed `tokenId`, or that lost `isCanonical`; a token name that now names several tokens; a market removed or re-pointed at a different token pair; the **same token pair at another market index (a renumbering)**; and, when quotes are given (both or neither), a quote that is missing, non-positive, not finite, or moved by more than 50 % between the two reads. A market added or a non-canonical token is advisory only. The XMR1 depeg (`-99.86 %`) is a `QUOTE_JUMP`; the non-canonical token is advisory without `CANONICAL_SPOT_ONLY`, so the quote check is the one that would have stopped the day. It complements `hl_shadow.check_spot_identity` (which pins one live snapshot); this one compares two.

### 6.2 The forensic (`state/fund/hl_shadow/rotation_calm_daily.parquet`, read-only)

25 days, 2026-11-05..2026-11-29, median absolute day `0.0515 %`. Flagged at `<= -5 %` or `>= +5 %`:

| day | net | x median day | cause |
|---|---|---|---|
| 2026-11-20 | **-12.25 %** | 238 | known: a real `-99.86 %` depeg of the non-canonical spot token `XMR1` (`docs/AGENT_HANDOFF.md` W23-C #10 S10) |
| 2026-11-25 | +5.75 % | 112 | **unexplained** |
| 2026-11-26 | +7.70 % | 150 | **unexplained** |
| 2026-11-28 | **+59.79 %** | 1,160 | **unexplained** |

Compounded over all 25 days: **+61.3 %**; without the four flagged days: **+1.0 %**. A hedged sleeve does not earn +60 % in a day; the record is **still poisoned** after the S10 identity fix, and three of its four bad days are positive, so a Sharpe read off it would flatter the sleeve, not just hurt it. `state/fund/hl_shadow_before_fix45/` agrees with the current file on its 6 overlapping days (max difference 0). No spot identity pin file (`spot_identity.json`) exists on this machine yet.

**Not done, and not this module's to do:** restating the stored days and restarting `rotation_calm`'s forward record are state actions on the owner's PC. Until then no `rotation_calm` statistic from this file is evidence in either direction.

## 7. The scoreboard (`build_snapshot`)

Eleven rows in fixed order (`1`..`10`, `roc_reset`). Each row is read from the repo, never asserted:

| # | Item | Status | Evidence read |
|---|---|---|---|
| 1 | `carry_sameday` | BUILT, OWNER OPEN | `apex/carry_sameday_and_glide_study.py` (Phase-A coverage gate, #302) and its registration; open: Tokyo VPS move, the live switch on the owner's go |
| 2 | `buy_the_breakers` | CLOSED, MEASURED FAIL | `apex/buy_the_breakers.py` imports clean (`PAPER_SHADOW_ONLY`); `reports/buy_the_breakers_holdout.json`: 29 events, mean net +0.08 %, t 0.26, double-cost mean -0.11 %, daily Sharpe 0.18: FAIL |
| 3 | fade size ramp | RAMP STEP 1 LIVE, record accruing | twin + 8 of 8 Lane B constants match the owner's table; no forward weekend in any state file yet, so step 1 (the owner's start) |
| 4 | `vol_premium` wing hedge | BUILT, OWNER OPEN | `apex/vol_premium_catbond.py`; open: a Deribit account and real historical wing quotes. The scoreboard only records whether `apex/missed_frontiers_f01_f08_engine.py` (F07, Wave 40-B) is in the checkout; it is not read or touched |
| 5 | stop / throttle | STUDY BUILT, GUARDS LANDED | `apex/stop_throttle_study.py`; Lane B #365 present (`apply_never_tighten_atr_stop_floor`, `evaluate_live_bocpd_and_o2_o4_guard`); promotion and `HL_EDGE.md` registration stay the owner's |
| 6 | `cascade_follow` | **DEVELOPMENT FAIL** | section 3 |
| 7 | maker-only re-runs | **DEVELOPMENT FAIL** | section 4 |
| 8 | Bybit/OKX data | BLOCKED, OWNER VPS | `scripts/fetch_bybit_okx_archives.py` exists; no `data/bybit` or `data/okx` on this machine |
| 9 | VENUE re-triage | ROUTED (4 of 9 families unblocked) | section 5 |
| 10 | `rotation_calm` + S20 | CODE GUARDS LANDED, STATE RESTART OPEN | sections 1 and 6 |
| V1 | `roc_reset` | CLOSED, MEASURED FAIL | `reports/roc_reset.json`: crypto book development Sharpe 1.06, FAILS HOLDOUT (#289) |

Every number in the snapshot is a fixed-point decimal string, a count or a bool; `snapshot_sha256` is the SHA-256 of the canonical JSON of the rest, and `verify_sweep_14c_snapshot(doc)` recomputes it and also rejects any float, any non-viewer-safe flag, any missing or reordered item and any claimed promotion. `python -m apex.sweep_14c_closure_engine [--out PATH] [--draws N] [--no-real-data]` prints the roll-up; with `--out` it writes the JSON (the only file this module can write, and only when asked).

**Data discovery.** `discover_roots` reads a worktree's `.git` pointer (`gitdir: <main>/.git/worktrees/<name>`, `commondir`) to find the main checkout, where the gitignored `data/` and `state/` live. Snapshots report which root a path came from (`checkout` or `main_checkout_via_git_pointer`), never a path.

## 8. Not done, and approvals this wave does not need

- No Lane B file, protected file or live config touched. The Lane B ramp is read, not edited; changing what a running book does is its own owner-approved Lane B PR.
- The 2026-11-21 `statarb_band` holdout controls: unrecoverable without reopening a holdout, so not recovered.
- Restating `rotation_calm`'s stored days, restarting its forward record, creating the spot identity pin: owner / PC actions.
- The magnet half of O2 and the real O4 radar against history: no historical liquidation map exists; forward-only.
- `docs/AGENT_HANDOFF.md` is not in this wave's owned files: the handoff entry for this wave is left to the merging agent (the verification block below is what to paste).

## 9. Verification (WITHOUT `PYTHONMALLOC=malloc`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`)

Recorded in the PR description at the head SHA it was run on; the commands are:

```
pytest -q tests/test_wave40g_sweep_14c_closure.py tests/test_trial_count_lockstep.py tests/test_statarb_band.py tests/test_live_reachability.py tests/test_lane_guard.py
pytest -q tests/test_live_edge_validator.py tests/test_tuesday_strategy_certifier.py tests/test_live_edge_scanner.py tests/test_trackf_bugs_leadlag_archives.py
python -m apex.security_audit --root .                                    # 7/7 PASS, 0 violations
python scripts/check_lane_guard.py --base feat/agent-desk --head HEAD     # PASS_LANE_A, 0 Lane B files
python -m apex.sweep_14c_closure_engine --draws 100                       # the real-data scoreboard (needs data/ and state/)
```
