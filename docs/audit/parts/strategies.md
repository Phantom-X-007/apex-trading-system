# Audit part: strategies (sections 2, 8 and 11 of docs/FULL_AUDIT_PROMPT.md)

Workstream S, branch `audit_strat`, base PC HEAD ce2f50a. Snapshot used: `state/` and `reports/` (read-only, 2026-11-21 03:00 UTC). No
`data/`, so nothing was re-run on market data and no holdout was opened. The strategy table is `docs/audit/STRATEGY_TABLE.md`.

## 1. Summary for the owner

**None of the books APEX trades or plans to trade has evidence that would survive the firm's own deflated-Sharpe test at 302 trials.**

- The book that runs on the testnet, carry at 5x with inverse-vol weights, made -6.9 % a year (Sharpe -0.33) when replayed on 2024-2026.
- The mainnet pilot at 3x and a 5 % coin cap made -12.6 % a year in development.
- The carry's one good holdout (Sharpe 1.14) was measured on a book that the drawdown throttle had cut to well under half the pilot's real
  size for the whole holdout. It is not a test of the pilot.

**Two things matter most.**

1. **The pilot is a different book from the testnet's.** At a 5 % cap, 27 of today's 32 carry legs sit at the cap. The pilot is therefore
   an equal-weight, dollar-neutral book at about 1.5x gross. The testnet runs an inverse-vol book at 4.2x gross and 46 % net short.
   - The testnet's forward record says almost nothing about the pilot.
   - No replay or forward record exists of the pilot at its own size.
   - Before arming, run a paper "pilot twin" (drafted).
2. **The carry's weakness is an information delay, and the venue already offers a cure.** The live carry sees Binance funding a day late,
   because the PC cannot reach Binance. That day of delay is what turned the registered Sharpe into about zero. Hyperliquid's own
   `predictedFundings` reply carries Binance's current rate, and APEX already downloads it every pass and throws that part away. Recording it
   is the cheapest, most promising change in the whole estate (idea 1).

**On research discipline.** GPT's "two scored days after eight weeks" was real (copy_book) and is fixed. Most forward "CANDIDATE" bars are
passed by a book with no edge about 40 % of the time. The app calls books "ready for review" on even less. Most studies would let a holdout
be re-read, and one (cap_switch) had no holdout guard at all (fixed).

**The LLM parts have no route to orders.**

## 2. Findings

Severity: **critical** = can lose real money soon; **high** = changes whether mainnet should be armed or what the evidence means;
**medium** = changes a decision or a record; **low** = bounded or cosmetic.

| ID | Sev | Title | Blocks mainnet | Status |
|---|---|---|---|---|
| S01 | high | The pilot's book (5 % cap) is equal-weight and dollar-neutral, and nothing records it; the testnet is a different book | yes | open; record drafted (`docs/pending/audit_pilot_twin.md`) |
| S03 | high | Holdouts carry the development drawdown into the holdout through the throttle (carry_timing: 324/324 days throttled) | yes | drafted (`pending_fixes/S03.md`) |
| S02 | medium | New carry targets reach the book 6-26 h after the decision close (49.5 h for `stack`), and research assumes the close | no | drafted (`pending_fixes/S02.md`, ships OFF) |
| S04 | medium | The risk committee's statistics, and the carry-variant studies, score the same-day signal that live cannot see | no | drafted (`pending_fixes/S04.md`) |
| S05 | medium | copy_book promoted on any number of scored days after 8 calendar weeks (2 days gave CANDIDATE) | no | **fixed** f2e9511 |
| S06 | medium | A holdout can be re-read under the same registration in 43 modules; statarb.py records after reading | no | drafted (`pending_fixes/S06.md`) |
| S07 | medium | Forward CANDIDATE and admission bars pass a zero-edge book 34-44 % of the time | no | drafted (`pending_fixes/S07.md`) |
| S08 | medium | Five studies printed "PASSES DEVELOPMENT" after a failed holdout (statarb_band, 2026-11-21) | no | **fixed** ff2620a |
| S09 | medium | The app's "ready for review to join a stack" notice fires at 4 weeks plus any gain, or 28 days plus any gain | no | drafted (`pending_fixes/S09.md`; app area) |
| S10 | medium | rotation_calm's forward record has one unexplained -12.25 % day that failed the book for good | no | open (PC command below) |
| S12 | medium | cap_switch's holdout could be read with no development pass and no record | no | **fixed** d192129 |
| S16 | medium | Regime dependence: the live-form carry made all of its money in 2026; bayes_band lost in 2025; DSR@302 is about 0 for all | yes (as evidence) | open (statistics) |
| S18 | medium | Forward implementation shortfall: the order-placing books kept about 75 % of their scored return over two weeks | no | open (measure) |
| S19 | medium | Owner picks from short forward samples bypass the trial count (stack_best, stack_core's mix) | no | open (governance) |
| S11 | low | The firm count counts clusters, not variants (factor_zoo's 438 formulas count as one) | no | open |
| S13 | low | registry.py, GROUND_TRUTH 4 and the dry run still describe the pilot as stack_combo / stack at 1.5x | no | open |
| S14 | low | cap_study's universe floor (5e5 on bulk-scale volume) is half the registered equivalent | no | open (PC check) |
| S15 | low | The carry's vol scale switches from the constant 3.46 to a 30-day estimate on 2026-12-05 | no | watch |
| S17 | low | CAUSALITY_PARITY says the 5 % cap makes the book "no longer dollar-balanced"; it makes it more balanced | no | correction |
| S20 | low | statarb_band's holdout ran no control (zeros reported) and repeats the whole-sample trade count | no | open |
| S21 | low | The 40 %-an-order gate makes the 5x book's largest leg (PAXG 0.4014) flicker in and out rather than vanish | no | open (refines P3) |

### S01 (high): the pilot holds an equal-weight, dollar-neutral carry book that has no record

- **Area:** live targets / mainnet.
- **Where:** `apex/live/mainnet.py:761-766` (stack_core: `RiskLimits(MAX_GROSS 2.0, MAX_COIN 0.05, 4.0)`, carry
  `MAINNET_CORE_CARRY_MULT` 3.0); `apex/desk/risk.py:56-76` (clip each coin, then scale the gross); `state/mainnet/config.json`
  (runner `stack_core`, builder on, exchange stops by weight).
- **Failure scenario:**
  - The owner arms the pilot believing it is "the testnet book at 3x".
  - At 3x, every leg whose weight exceeds 0.05 is clipped. On today's file that is 27 of 32, so the carry becomes 32 legs at about ±5 %:
    equal weight, net zero.
  - The testnet runs the same targets at 5x with no clip: inverse-vol, gross 4.17, net -0.46.
  - Their returns differ in sign exposure and in which legs carry the risk. The testnet's forward P&L is not a preview of the pilot's.
- **Evidence (verified):** `review` on `state/fund/hl_shadow/hl_core_targets.json` (as_of 2026-11-20).

  ```
  3x pre gross 2.503 pre net -0.275 post gross 1.532 post net -0.003 clipped 27 of 32 | long 0.765 short -0.767
  5x pre gross 4.172 pre net -0.458 post gross 4.172 post net -0.458 clipped 0 of 32 | long 1.857 short -2.315
  ```

  The committee's PC run agrees: "mainnet ... at the coin cap 27, gross 1.629" (`reports/stress_committee_20261121T011026Z.md`).
  - cap_study's development at 5 % was throttled on 645 of 649 days (avg gross 0.67), so it rarely saw this shape at full lever.
  - `state/mainnet/dry_run.json` (2026-11-20 05:17) predates the switch: "mainnet carry at 1.50x".
- **Fix:**
  - Run `docs/pending/audit_pilot_twin.md`: a paper book through `mainnet.run_kwargs(cfg)` with the venue's refusals, from now.
  - Re-run the dry run on the current config.
  - Decide explicitly whether the 5 % cap's equal weighting is wanted (it changes the strategy, not only its risk).
- **Effort:** S (wiring). **Blocks mainnet:** yes.

### S03 (high): holdouts inherit the development drawdown through the throttle

- **Area:** research design.
- **Where:** `apex/cap_study.py:210` (the peak carried from START); `measure(..., report_from=...)`; `apex/carry_timing.py` (the same replay).
- **Failure scenario:** a holdout reads as "the 3x book made Sharpe 1.14 with a 6 % drawdown". It was really a 0.6x book, cut down by the
  development loss. The pilot starts fresh at 3x and stops at 10 %, so it can never be on that path.
- **Evidence:** `reports/carry_timing_holdout.json` gives `days_throttled` 324/324 for every book; avg gross 0.679 (Monday) and 1.035
  (seven); the seven-tranche book fails only on max DD 10.11 % against 10 %. The 1x raw sleeves: 1.91 against 2.18.
  - Inferred: at the pilot's about 1.5 gross the Monday book's drawdown would be about 13 %.
- **Fix:** score path-dependent holdouts from a fresh start as well (`pending_fixes/S03.md`). Amend cap_study's registration before its
  holdout is ever opened.
- **Effort:** S. **Blocks mainnet:** yes, as a reading of the evidence.

### S02 (medium): carry targets reach the book late

- **Area:** live parity.
- **Where:**
  - `apex/fund/hl_shadow.py:41, 759-764` (`RUN_EVERY_H = 20`);
  - `apex/live/stack_exec.py:1206` (`scheduled = ... hx.due`);
  - `apex/live/hl_core_exec.py:62, 490-493`.
- **Failure scenario:**
  - A Monday rebalance decided at Tuesday 00:00 is filled hours later, or for `stack`, never: the next file came first.
  - The live form is already one day late in signal, so this adds up to a second day of delay.
- **Evidence (journals, verified):**
  - stack_core paper and testnet took as_of 11-19 at 06:34 and 05:52 (6.6 and 5.9 h).
  - stack_max took Monday 11-16 at 11-17 03:33 (3.6 h).
  - `stack` traded as_of 11-15 at 11-17 01:07 and next as_of 11-17 at 11-18 01:28, so it never traded Monday 11-16's weights.
  - Table in `pending_fixes/S02.md`.
  - CAUSALITY_PARITY P4's comfort ("one day late scored better", 2.73 against 2.37) is on the same-day record. It does not apply to the
    live form.
- **Fix:** trade on a new `as_of` (flag OFF by default); run hl_shadow keyed to the close (fund_tick, main agent).
- **Effort:** S. **Blocks mainnet:** no.

### S04 (medium): the same-day signal is scored where the live form is meant

- **Area:** research.
- **Where:**
  - `apex/stress_committee.py:934-941` (`carry_record`), 958-960 (`carry_variants`);
  - `hl_plus.py:113, 165, 237`; `hl_size.py:191, 230`; `hl_turnover.py:71`; `hl_angles.py:254`; `meta_alloc.py:325`; `hl_hold.py:126`;
  - `event_blacklist.py:166`.
- **Failure scenario:** the owner reads the committee's carry row (Sharpe 1.34, PBO 0.066, "bug probes" +1 day 1.61) or event_blacklist's
  verdict as statements about the live book. They are about a signal the live book cannot see.
- **Evidence:** all of those lines compute `-binance_funding(...).rolling(7, min_periods=5).sum()` with no `shift(1)`; cap_study's
  `carry_signal` (the live form) has the shift.
- **Fix:** `pending_fixes/S04.md`.
- **Effort:** S. **Blocks mainnet:** no.

### S05 (medium, fixed): copy_book's verdict on two scored days

- **Area:** governance.
- **Where:** `apex/copy_book.py:503-520`, which had `weeks` from the calendar and `CANDIDATE if n > 1 ...`.
- **Failure scenario:** the wallet and vault recorders stop (as fwd_desk has since 2026-11-20 ~09:25), the book has 2 scored days, and at 8
  calendar weeks it becomes a CANDIDATE.
  - Under no skill, P(t >= 2) on 2 observations is 0.148 one-sided, against 0.025 asymptotically.
- **Evidence:** `tests/test_audit_strategies.py::test_copy_book_two_scored_days_after_eight_calendar_weeks_is_not_a_candidate` failed before
  the fix.
- **Fix:** no verdict until 90 % of calendar days are scored (`MIN_SCORED_SHARE`); a full record is judged as registered.
- **Effort:** S. **Blocks mainnet:** no. **Status:** fixed in f2e9511. The same pattern in whale_exit (`len(b) >= 2`, whale_exit.py:380) is
  drafted, not changed (S07), because a minimum event count is a change to the bar.

### S06 (medium): a second holdout opening is not refused

- **Area:** governance.
- **Where:** 43 modules with `print("note: ... opened before, so this repeats the same numbers")` and then the read: e.g.
  `apex/cap_study.py:399-405`, `apex/statarb_band.py:117-124`, `apex/holiday_fade.py:195-200`.
  - `apex/statarb.py:214-220` records the opening after reading.
  - Only `carry_timing.py:252` and `factor_loop.py:368` refuse.
- **Failure scenario:** a rule is changed after a holdout failure and re-run on the same holdout under the same registration. GROUND_TRUTH 5
  says this is refused.
- **Evidence:** `grep -l "opened before" apex/*.py | wc -l` gives 43.
- **Fix:** `pending_fixes/S06.md`.
- **Effort:** M. **Blocks mainnet:** no.

### S07 (medium): forward bars that a zero-edge book passes

- **Area:** governance and statistics.
- **Where:**
  - `apex/fund/hl_shadow.py:714-737`;
  - `apex/fund/xyz_shadow.py:175-188`; `apex/fund/statarb_shadow.py:28-40`; `apex/profit_lock.py:144-160`;
  - `apex/live/dynamic.py:285`; `apex/whale_exit.py:370-381`.
- **Evidence:** simulations in this audit at each book's own forward sd.

  | Bar | P(pass, zero edge) |
  |---|---|
  | hl_core 12-week bar | 0.37 |
  | core_turbo_30's | 0.44 |
  | xyz/statarb Sharpe > 0.5 at 12 weeks | 0.41 |
  | the same at 26 weeks | 0.36 |
  | dynamic admission | 0.34-0.40 |

  QUANT_SWEEP's "about one false CANDIDATE" among 8 xyz books is about three.
- **Fix:** `pending_fixes/S07.md` (coverage, a PSR > 0.95 add-on, minimum events, P0 shown beside every CANDIDATE).
- **Effort:** S each. **Blocks mainnet:** no.

### S08 (medium, fixed): "PASSES DEVELOPMENT" after a failed holdout

- **Area:** research reporting.
- **Where:** the final verdict line of `apex/statarb_band.py`, `rebalance_clock.py`, `lockup_short.py`, `crowd_gate.py` and
  `vol_band_matched.py`.
- **Evidence:** `reports/statarb_band_20261121T011321Z.json` has holdout Sharpe -2.33, `"passes": false` and `"verdict": "PASSES
  DEVELOPMENT"`. The tests `test_final_verdict_names_a_failed_holdout` and `test_statarb_band_failed_holdout_is_reported_as_failed` failed
  before the fix.
- **Fix:** shared `hl_more.final_verdict` returns "FAILS HOLDOUT".
- **Effort:** S. **Status:** fixed in ff2620a.

### S09 (medium): the app's "ready for review" notices

- **Where:** `apex/app/data.py:1163-1170, 1195`.
- **Evidence:**
  - `weeks >= READY_WEEKS (4) and return > 0 and verdict != FAILED`;
  - desk books `ready = len(sc) >= 28 and eq > 1`, while their registered bar is t >= 3.9 with both halves positive.
- **Fix:** `pending_fixes/S09.md` (another workstream's file).
- **Effort:** S. **Blocks mainnet:** no.

### S10 (medium): rotation_calm's -12.25 % day

- **Where:** `state/fund/hl_shadow/rotation_calm_daily.parquet`, 2026-11-20 = -0.12250. The previous 15 days range from -0.18 % to +0.31 %.
  `apex/hl_search2.py:260-300` (`rotation_book`, live=True since the sweep fix), `apex/fund/hl_shadow.py:219-249` (`spot_markets` re-picks
  each token's most-traded USDC pair every run, with no identity check).
- **Failure scenario:**
  - The book's legs are 1/5/1.5 = 0.133 of capital, so -12.25 % needs one leg's spot-less-perp return of about -92 %, or a stack of
    charges. The margin model charges at most about 0.7 % a liquidation.
  - A switched or broken spot price would do it.
  - Stored days are never rewritten, so the book is FAILED for good on what may be an artifact. The sweep's fix of the same day already says
    the earlier days are understated.
- **Fix:** check on the PC (section 4). If it is an artifact, the main agent writes a note beside the record and an identity check on the
  spot pair, as `checked_market` does for Binance.
- **Effort:** S. **Blocks mainnet:** no (rotation_calm is not traded). The same `refresh_pairs` path feeds hype_carry and the HYPE half of
  hl_core. Those were normal that day (-0.02 % / +0.35 %).

### S16 (medium): regime dependence and deflation

| Record | Sharpe | Years | DSR@302 | Sharpe needed for DSR 0.9 |
|---|---|---|---|---|
| hl_core registered (cl. 51, same-day) | 2.37 | 1.8 | 0.36 | 3.59 |
| carry same-day, 2023-12..2026-09 | 1.34 | 2.8 | 0.015 | 3.40 |
| **carry live form 1x, 2024-01..2026-09** | 0.69 | 2.7 | 0.001 | 3.42 |
| carry live form, development 2024-02..2025-11 | 0.01 | 1.8 | 0.000 | 3.60 |
| carry live form, holdout (1x raw) | 1.91 | 0.9 | 0.25 | 4.00 |
| bayes_band 2020-2026 | 0.91 | 6.8 | 0.000 | 3.13 |
| weekend_fade 2025-12..2026-11 | 2.77 | 1.0 | 0.55 | 3.94 |
| stack_core testnet replay | -0.33 | 2.7 | 0 | - |
| stack_core pilot, development | -0.99 | 1.8 | 0 | - |

- Expected maximum Sharpe of 302 zero-edge trials at sd 0.91: 2.64 (2.96 at 1,000, 3.36 at 5,000).
- By year (committee): carry same-day 2023 0.98 / 2024 1.68 / 2025 0.48 / 2026 2.02; Binance-list carry 2022 -1.47 / 2025 -0.31 / 2026
  -0.17; band 2025 -0.53.
- PBO (committee): carry family 0.066 (same-day variants), band grid 0.338, **fade grid 0.60**.
- Overlapping samples: the weekly-held carry makes daily paired differences autocorrelated. carry_timing's "seven less Monday t 3.63 / 0.76"
  uses an iid t and overstates; use Newey-West at lag 7 (the drafts do).
- Selection: "best of 66 zero-edge books over 11 days shows Sharpe 13.7" (committee). The forward Sharpes the owner picked from (12.3 for
  core_turbo_30 over 15 days) are inside that.

### S18 (medium): forward implementation shortfall

- hl_core as orders (`state/hl_core_exec/paper`) made +2.72 % from 2026-11-05 to 11-20, against its scored record's +3.47 %.
- `stack` made +3.53 % against `full_stack_daily`'s +4.79 %.
- About a quarter of the scored return is lost between the scorer and the order path in two weeks: flat 6.5 bp, fill delay (S02), rounding
  and the hedge's spot fees. A short sample.
- **Fix:** report this paired shortfall daily on the scoreboard, and score the pilot twin from its own fills.

### S19 (medium): owner picks bypass the trial count

- HL_EDGE 76 (`stack_best`: three picks "each failed its own test ... trade here on the owner's instruction").
- HL_EDGE 109 (stack_core's mix picked on 9-19 Nov forward data).
- HL_EDGE 108 ("owner's go ... no new trial").
- Choosing what to trade from about 66 forward books after 1-2 weeks is the largest single multiple-testing step in the estate, and it is
  counted as zero trials.
- **Fix (governance):** every owner pick is written as a registration with a forward bar of its own, and the pick adds one trial.

### Low findings

- **S11:** HL_EDGE 98 counts `factor_zoo`'s 438 formulas as one firm trial (deflated inside at 302 + 438). cap_study's 6 caps, the fade
  grid's 20 and the band grid's 18 likewise. The firm's 302 understates the number of returns looked at. Expected maximum Sharpe moves from
  2.64 (302) to 2.96 (1,000).
- **S13:** `apex/registry.py` ("stack_combo ... The testnet account and the mainnet pilot run it"; "mainnet_pilot ... stack_dyn"),
  GROUND_TRUTH 4 ("Runner: stack_combo in DEFAULTS") and `state/mainnet/dry_run.json` (stack at 1.5x) all disagree with `config.json`
  (stack_core).
- **S14:** `cap_study.carry_book` uses `hl_shadow.carry_weights(... floor=5e5)` on `extended_panel`'s bulk-scale volume. HL_EDGE line 136
  registers $1M bulk as equal to $0.5M candle. Whether the floor binds (top 50 usually does) is a PC check.
- **S15:** `hl_shadow.sleeve_scale` (hl_shadow.py:454-458) switches from the constant 3.46 to TARGET_VOL / realised vol at 30 live days
  (2026-12-05). The forward sd so far (0.175 %/day) would give about 3.0, but a calm 30 days can give far more (cap 25). The 6x gross and
  the 5 % coin cap bound it. Watch the day.
- **S17:** CAUSALITY_PARITY 2026-11-20 table 2, carry row (c): "the inverse-vol shape is clipped and then gross-scaled, so the book is no
  longer dollar-balanced". Measured on today's file, the clip takes net from -0.275 to -0.003.
- **S20:** `apex/statarb_band.py:147` calls `judge(..., 0)`, so the holdout's `control_mean/sd/best` are 0.0 by construction (the holdout
  bar does not use them). `trades` is `_net`'s count over the whole panel in both periods (31,446 twice).
- **S21:** `state/hl_core_exec/stack_core/tickets.log:25` blocks PAXG at 40.1 % of equity, and line 64 passes it at 39.5 % on the next pass.
  P3's "removed whole" holds only while the price keeps the leg above 40 %.

## 3. Section 8: research process and governance

| Control | Enforced in code? | Where it can be bypassed |
|---|---|---|
| Register before running | No code check. `research_jobs.RESEARCH` whitelists what the app's queue runs, nothing more. | `python -m apex.<study> run` from any shell needs no registration. |
| Holdout opened once, recorded first | Recorded first in most modules (`_note_opened` before the read). **A second opening is refused only in carry_timing and factor_loop.** | 43 modules re-read with a note (S06). `statarb.py` records after reading. cap_switch had no guard (S12, fixed). The opened files are outside git and editable. |
| Trial count in sync | Yes: `tests/test_evidence_laneD.py::test_the_trial_count_is_the_registrys_latest` (29 passed here). `REGISTRY_TRIALS = 302` equals HL_EDGE's last "Trial count goes to 302". | Counts clusters, not variants (S11). Owner picks count zero (S19). `perp_book` deflates at the old `BOOK_VAR_SR` (0.45 sd) and reads high. |
| Development and holdout separate | cap_study cuts every input at DEV_END (`cut`). statarb_band and most hl_* modules compute on the full panel and slice; this is causal but not truncated. | A non-causal step added later would leak silently where inputs are not truncated. |
| Forward-desk / CANDIDATE bar | Each scorer has its own bar. | 34-44 % false-pass rates (S07); calendar weeks with no coverage check (S05 fixed for copy_book); app notices below the bar (S09). The t >= 3.9 bar at 28 days: P(\|t_27\| >= 3.9) = 5.8e-4, 6.0x the normal tail (QUANT_SWEEP confirmed). |
| LLM components kept from authority | **Yes.** `grep` of `apex/live`, `apex/fund/{hl_shadow,estate_shadow,xyz_shadow,macro_shadow}`, `apex/desk/{execution,risk}` finds no import of `committee`, `llm_desk`, `idea_mill`, `factor_loop` or `desk.llm`. The committee is off unless `APEX_COMMITTEE_PROVIDER` is set (committee.py:9-11); llm_desk is off until `enable` (fund_tick.py:580). factor_loop's model sees development scores only, and every scored formula is counted in its DSR (HL_EDGE 120). | The owner can still act on an LLM output by hand. The idea mill's ideas enter only through a registration. |

GPT's claim ("a promotion decision based on just two scored days after eight calendar weeks"): **verified and fixed** for copy_book (S05).
The same calendar-weeks pattern without a coverage check is in xyz_shadow, statarb_shadow, profit_lock, the estate verdicts and ma_trend. It
is not changed (registered bars); proposal S07.

## 4. Section 11: ten new strategies or combinations (drafts in `docs/pending/`, none run)

| # | Draft | Kind | Mechanism / counterparty | Data | Capacity | Why not dead in HL_EDGE |
|---|---|---|---|---|---|---|
| 1 | `audit_carry_sameday.md` | timing / cross-venue data | The carry with **same-day** Binance funding read from HL's `predictedFundings` (BinPerp), which venue_recorder already fetches and drops. Crowded Binance leverage pays and reverts. | Have, after a recorder change (SHADOW) | as the carry, $250k measured | Only the same-day signal has development evidence. It was never observable live; 125/129 kept Binance as the reference. |
| 2 | `audit_carry_rebuild_4h.md` | signal fidelity (measurement) | The premium rebuild on each coin's real interval (4h coins track 0.72-0.85 today) | Have (premium cache, funding_raw, cap_switch intervals) | - | Never measured. cap_study scores settled funding, not the rebuild. |
| 3 | `audit_pilot_twin.md` | portfolio construction / record | The exact pilot book on paper with the venue's refusals | Have | $5k | No record of this book exists (S01). |
| 4 | `audit_carry_maker24.md` | execution / microstructure | The weekly rebalance resting post-only for 24 h, takers paying spread. At about 50x a year turnover each bp saved is about 0.5 %/yr. | Have (tape since 11-05) | improves capacity | maker_exec_251 tested minutes of patience on hourly orders, not a day on a weekly book |
| 5 | `audit_fade_cross_only.md` | parity-driven | The weekend fade on the cross-margin builder markets the pilot can open | Have (today's modes only) | small | Never scored on the openable subset |
| 6 | `audit_idle_yield.md` | treasury | HL USDC lending on the pilot's idle cash, if it still backs margin | Rate recorded; rule unknown | about +1-2 %/yr on idle | Cluster 140 estimated it and left it open "only an account can show" |
| 7 | `audit_carry_glide_late.md` | timing | Cluster 130's daily rebuild and 25 % glide on the **late** signal, forward only | Have | as the carry | 130 was tested only on the same-day signal |
| 8 | `audit_fade_residual.md` | cross-asset / event | Fade each builder market's weekend move net of its BTC beta | Have | small | 112/113 did not separate a crypto-explained move from the residual |
| 9 | `audit_outcome_xvenue.md` | cross-venue / event | The same event on HIP-4 and Polymarket, locked gap net of fees | Needs the server and the owner's legal decision | tens of $k | All outcome studies are single-venue |
| 10 | `audit_fade_index_hedged.md` | portfolio construction | Keep the fade at stress size and hedge its net with `xyz:XYZ100`, instead of the 0.10 net cap that leaves about 7 % of it | Have | small | No study hedges the fade's net exposure |

Honest note: after 302 trials on this venue's daily data, new alpha is scarce. Ideas 1, 2, 4 and 7 attack the carry's information and
execution losses, which are measured and large. 3 and 6 are construction and treasury. 5, 8 and 10 fix the fade's mismatch with what can be
traded. 9 waits on the server and a legal decision.

## 5. Tests and commits

- Before: `tests/test_live_causality.py tests/test_causality_sweep.py tests/test_cap_study.py tests/test_carry_timing.py` **101 passed**.
  `tests/test_copy_book.py tests/test_whale_exit.py tests/test_statarb_band.py tests/test_rebalance_clock.py tests/test_lockup_short.py
  tests/test_crowd_gate.py tests/test_vol_band_matched.py` **62 passed**. `tests/test_evidence_laneD.py` **29 passed**.
- New: `tests/test_audit_strategies.py` (7 tests). Six failed before their fixes: five on assertions or `AttributeError` before S05/S08,
  and the cap_switch test before S12. The seventh, the full-record check, passed before and after by design: a full record is still judged
  as registered.
- After all three fixes: `tests/test_audit_strategies.py tests/test_cap_switch.py tests/test_copy_book.py tests/test_statarb_band.py
  tests/test_rebalance_clock.py tests/test_lockup_short.py tests/test_crowd_gate.py tests/test_vol_band_matched.py tests/test_whale_exit.py
  tests/test_evidence_laneD.py` **105 passed**.
- Commits on `audit_strat`:
  - f2e9511: S05 copy_book coverage guard.
  - ff2620a: S08 final_verdict.
  - d192129: S12 cap_switch holdout gate.
- The full suite was not run here (about 40 minutes on the PC; `deploy/`- and Windows-specific tests are out of scope). Recommended on the
  PC: `python -m pytest -q`.

## 6. Could not verify here (exact commands for the PC; all read only)

1. **S10, rotation_calm's -12.25 %.**

   ```
   python -c "import pandas as pd,glob; [print(f, pd.read_parquet(f).loc['2026-11-17':].to_string()) for f in sorted(glob.glob('data/hl/live/pairs/*.parquet'))]"
   ```

   Look for a spot close that jumps on 2026-11-20 while its perp does not.
2. **S14, does the 5e5 floor bind in development?** Development only, reads no holdout.

   ```
   python -c "from apex.cap_study import load_history,cut,DEV_END; from apex.hl_edge import universe; d=cut(load_history(),DEV_END); a,_=universe(d['V'],50,5e5); b,_=universe(d['V'],50,1e6); print(int((a!=b).sum().sum()), int(a.sum().sum()))"
   ```

3. **Bulk funding units at the seam** (load_native divides an annualised `sum_funding` by 365):

   ```
   python -c "from apex.hl_search3 import extended_panel; d=extended_panel('2026-09-30'); print(d['F']['BTC'].loc['2026-03-25':'2026-04-12'])"
   ```

   Expect about 3e-4 a day on both sides of 2026-04-03.
4. **Idea 1, the BinPerp entry in the public reply:**

   ```
   python -c "import requests; r=requests.post('https://api.hyperliquid.xyz/info',json={'type':'predictedFundings'},timeout=10).json(); print([x for x in r if x[0]=='BTC'])"
   ```

5. **Holdout-opened files** (not in the snapshot): `dir reports\*opened*.txt`, then `type reports\carry_timing_holdout_opened.txt`.
   Expect `carry_timing 2026-11-21T02:39...` once.
6. **S01 on the live file at any time:**

   ```
   python -c "import json; from apex.desk.risk import review,RiskLimits; t=json.load(open('state/fund/hl_shadow/hl_core_targets.json'))['binance_sleeve_perps']; d=review({c:6*w for c,w in t.items()},{},1.0,1.0,cycle_id='x',limits=RiskLimits(2.0,0.05,4.0,48)); print(sum(abs(v) for v in d.targets.values()), sum(d.targets.values()), sum(abs(6*w)>0.05 for w in t.values()), len(t))"
   ```

7. **The dry run on the current config:** the app's Go live dry run, or `python -m apex.live.mainnet --dry-run`. It uses a keyless public ccxt client; `_record_only` records orders and signs nothing.
8. **The full test suite:** `python -m pytest -q`.

## 7. Seen elsewhere (other workstreams)

- **Execution (DST-4 evidence).** `state/hl_core_exec/stack_core/testnet/journal.jsonl` holds several "traded" passes under one cycle id
  within an hour:
  - `hlcore-2026-11-19-2026112023` at 23:20, 23:26, 23:34, 23:41, 23:48 and 23:58 (14, 1, 0, 0, 0, 0 orders);
  - `...2026112100` at 00:03 (8 orders) and 00:37 (14 orders, all ok).

  If client ids are `sha256(cycle|coin|leg)`, a coin traded in both passes reuses its id. Check whether the 00:37 orders were deduplicated
  by the venue or the ids differ.
- **Docs.**
  - GROUND_TRUTH 5 says a second holdout opening is refused (false in 43 modules).
  - GROUND_TRUTH 4 and registry.py name stack_combo as the pilot.
  - HL_EDGE 109's "3x = core_turbo_30's level" (P1) still stands uncorrected.
  - The handover's "carry_timing ... holdout opens once, queued now" is already done, and it failed (`reports/carry_timing_holdout.json`,
    2026-11-21 02:39). HL_EDGE has no result line for it yet (main agent).
- **App.** S09: notices below the registered bar.
- **Data.** `state/crypto_book/journal.jsonl` warns every tick "stale coin TON: last bar 2026-06-15 ... 3808 h behind ... (delisted?)". A
  delisted coin is still in the crypto book's list.
- **Operations.**
  - `hl_shadow` runs on a drifting 20-hour cadence. It should be keyed to 00:00 UTC plus the premium file's arrival (fund_tick, main
    agent).
  - The as_of 11-20 file was being written at 02:07 while the 02:20 testnet pass still traded as_of 11-19.
