# APEX strategy table (audit 2026-11-21, strategies workstream)

Scope: section 2 of docs/FULL_AUDIT_PROMPT.md.

- Source: the code at HEAD ce2f50a and the read-only snapshot of `state/` and `reports/` (PC, 2026-11-21 03:00 UTC). `data/` is not
  here, so no study was re-run.
- Findings are named S01 and so on. They are explained in `docs/audit/parts/strategies.md`.
- Abbreviations: **Reg** = registration in HL_EDGE; **fwd** = forward record; **DSR@302** = deflated Sharpe at the firm's 302 trials with
  the cross-trial sd of 0.91 (normal approximation in the audit, the committee's PC figures where cited).
- Verified = read in code or computed from the snapshot. Inferred = argued, not computed.

## A. Books that trade or are set to trade

### A1. `stack_core`, the testnet copy (demo money, gear 1, runner.txt = stack_core)

| Check | Result |
|---|---|
| Parts as run | Carry at `CORE_CARRY_MULT` 5.0 x throttle (stack_exec.py:1423-1440).<br>bayes_band at 0.25, net-capped: "crypto at 70 %" in the last pass, `last_run.json` 2026-11-21 01:50.<br>The weekend fade, stress-scaled x0.267 and then net-capped at 0.10 xyz. Its legs live on a paper shadow, because the testnet lists no builder markets.<br>No HYPE hedge. Limits `LIMITS_MAX` (6x gross, 1.25 a coin, 6x turnover), flat at 25 % / 8 %. |
| Evidence cited | HL_EDGE 109 (owner's pick 2026-11-20, forward 9-19 Nov). "3x = core_turbo_30's level" (cluster 54); 5x by the 06:00 amendment, with no evidence at 5x. |
| Logic vs registration | **P1 verified**: carry exposure = K·k·w against core_turbo_30's 1.5·k·w, so 3.33x the cited evidence at 5x.<br>Fade live is about 7 % of its scored size: the 2026-11-15 legs sum to about 0.07 gross (`testnet/fade_legs.json`).<br>bayes_band is cut by the net cap. |
| Causality | `tests/test_live_causality.py` + `tests/test_causality_sweep.py` + cap_study/carry_timing tests: **101 passed** here. No new leak found. |
| Parity: lag | **Signal one day late** (refresh_carry `shift(1)`); the registered record used the same-day signal (HL_EDGE 119). **Fill 5.9-26 h after the decision close** (S02). |
| Parity: day | Monday, as the live form. The weekday sensitivity is large: development Mon 0.01 against Tue 1.42 (not evidence). |
| Parity: universe | Live: candle volume, $0.5M floor, frozen top-65 list. cap_study: bulk-scale volume with the same 5e5 floor (half the registered equivalent). Low (S14). |
| Parity: cost | Paper flat 6.5 bp; research 6.5/10.5; real testnet slippage about 6 bp. |
| Parity: funding | HL hourly, summed per day, long pays positive: right sign and interval. The signal's rebuild uses the 8 h formula on 4 h coins too (tracking 0.72-0.85; idea 2). |
| Parity: sizing | `sleeve_scale` constant 3.46 until 30 fwd days (2026-12-05), then 0.10 / realised vol on 30-90 days: a step change (S15). Throttle reads the paper book's equity (D6). |
| Parity: caps | The 40 %-an-order gate blocked PAXG (0.4014) on the paper book on 2026-11-20 06:34 (`stack_core/tickets.log:25`), then passed it at 39.5 % on the next pass. The leg flickers at the threshold rather than being removed whole (refines P3, S21). |
| Statistics | Committee replay of this runner 2024-02..2026-09: **-6.9 %/yr, Sharpe -0.33, max DD 27.1 %**. By year 2024 -0.5, 2025 -0.4, 2026 0.62. DSR 0.003 (@0.45 sd). Forward: 1 day. |
| Economics | Carry: 2023-12..2026-09 split 9.5 %/yr price and 5.5 %/yr funding; the long leg's price +23 %, the short leg -13.5 % (committee). So it is mostly a crowding-reversal premium, not funding.<br>Double cost: the seven-tranche development book at double cost is Sharpe 0.07; the Monday form at double cost is not reported.<br>Capacity $250k on 16 days of tape. |
| Verdict | **No evidence for the book as run.** It is a forward record only. Its 5x inverse-vol shape is not the pilot's (S01). |

### A2. `stack_core`, the mainnet pilot (unarmed; `state/mainnet/config.json`)

| Check | Result |
|---|---|
| Parts as configured | `mainnet.run_kwargs` "stack_core" (mainnet.py:761-766): carry 3.0 x throttle, `RiskLimits(2.0, 0.05, 4.0)`, band 0.25, fade on cross-margin builder markets only (`builder: true`, unified account), exchange stops by weight (`exch_stop_leg_loss` 0.005), $5k cap, flat at 10 % / 3 %, no hedge. |
| Shape (verified, today's file) | **27 of 32 carry legs clipped to 5 %.** Gross 1.53, net -0.003, longs 0.765 / shorts -0.767. The 2x gross cap does not bind.<br>So the pilot's carry is an **equal-weight dollar-neutral thirds book**, not the inverse-vol book (S01). CAUSALITY_PARITY's "no longer dollar-balanced" at the 5 % cap has the sign of the effect backwards (S17). |
| Evidence | cap_study development at 5 %: **Sharpe -0.99, -12.6 %/yr, DD 23.6 %**, throttled on 645 of 649 days, avg gross 0.67. It would have been flattened by 2024-03-31. The holdout is locked.<br>carry_timing's holdout Monday 3x (cap 5 %): 1.14, but at 0.68 avg gross, throttled 324/324 days (S03). |
| Forward | None of this book. `dry_run.json` (2026-11-20 05:17) is the older `stack` runner at 1.5x. |
| Verdict | **Not supported by any record at its own shape and leverage.** The pilot twin is proposed (`docs/pending/audit_pilot_twin.md`). |

### A3. The parts, one by one

| Part | Reg / cluster | Live code | Research code | Lag / timing parity | Statistics (the PC committee report unless noted) | Economics |
|---|---|---|---|---|---|---|
| Carry (`binance_carry` / hl_core carry) | 43-45, 51; live form restated in 119 | hl_shadow.carry_weights / refresh_carry / core_targets, stack_exec.stack_targets | hl_search3.binance_carry_record (**no shift**); cap_study.carry_signal (shift 1) | Signal one day late live; the record same-day. Fill 6-26 h late (S02). | Same-day record 1.34 (2023-12..2026-09), DSR@302 0.015.<br>Live form 1x: development 0.01, holdout 1.91, whole 0.69 ("almost all from 2026").<br>By year (same-day): 2023 0.98, 2024 1.68, 2025 0.48, 2026 2.02. Binance-list carry: 2022 -1.47, 2025 -0.31, 2026 -0.17. | Crowded leverage on Binance pays funding, and crowded coins revert. Mostly the long leg's price. |
| bayes_band | 231, 232, 236 | estate_shadow.bayes_band_extras (HL 1h bars) | bayes_v2 band_vt on Binance 1h | Cluster 236: signs agree 98.3 %, daily correlation 0.998. Fills: same-side changes wait for the 1 % `SLEEVE_DRIFT` (P8). | 0.91 over 2020-2026, DSR@302 0. By year 2022 0.43, **2025 -0.53**, 2026 1.02. Band-grid PBO 0.338. fwd 11 days +8.5 % at 1.0. | Time-series trend on 20 majors; diffuse counterparty. 2026 was seen when the mode was picked. |
| Weekend fade | 62 (11), 73, 112 | stack_exec.fade_targets / hl_xyz.fade_from_prices | hl_xyz.weekend_fade / fade_event | Research measures and fills at the Sunday 20:00 4h close; live at the mid of the first pass inside 20:00-22:00 (stack step of the HH:06 tick; testnet loop HH:20). `stale_info` weekly 1.44. | 2.77 (2025-12..2026-11, about 50 weekends), DSR@302 about 0.55. **Fade-grid PBO 0.60.** Failed to replicate on Binance (112). fwd 2 weekends +0.4 %. | Weekend traders in thin builder books are paid out at the oracle snap. Live size is about 7 % of scored; mainnet only cross markets (idea 5). |
| HYPE hedge | 44, 50 (`hype_carry`) | hl_core_exec spot + perp | hl_search2 fixed_with_margin | Off in stack_core and mainnet (a plain account cannot use spot HYPE). | fwd +0.16 % in 16 days. | Funding on the HYPE perp. |

## B. Paper runners (state/hl_core_exec/*, $10,000 paper each)

Forward implementation shortfall, measured (S18): `paper` (the hl_core book as orders) made **+2.72 %** from 2026-11-05 to 2026-11-20,
against its scored record `hl_core_daily` **+3.47 %** over the same days. `stack` made +3.53 % (2026-11-06..11-20) against `full_stack_daily`'s
+4.79 % (11-07..11-19). On these two weeks the order-placing book kept about 75 % of the scored return.

| Runner | Reg | What it holds | Journal | Paper return | Note |
|---|---|---|---|---|---|
| `paper` (hl_core) | 51 | hl_core targets as written (half carry, a third hedge) | 21 cycles 11-05..11-20 | +2.72 % | Scored record +3.47 % |
| `stack` | 69, 108 | carry 1x (x2 in stack_targets), hedge, fade | 22 | +3.53 % | **Monday 11-16's weights never traded**: as_of 11-15 at 11-17 01:07, then 11-17 at 11-18 01:28 (S02) |
| `stack_c` | 141 | carry on 100 coins, 5 % cap | 19 | +2.18 % | |
| `stack_n` | 150+ | carry + unlocks netted | 20 | -0.26 % | |
| `stack_max` | 138, 96 | eight parts, carry lever via combo | 37 | +1.49 % | |
| `stack_lab` | 225, 231 | stack_c + bayes_band 0.12 | 38 | +3.31 % | |
| `stack_all` | 73 | stack_max + two chassis rules | 22 | -0.15 % | |
| `stack_best` | 76 | stack_all + **three picks that failed their own tests** | 26 | -0.30 % | Owner's instruction; not a registered pass (S19) |
| `stack_dyn` | 77, 79 | every sleeve at governed shares | 29 | -0.53 % | Admission bar passes a zero-edge sleeve 34-40 % (S07) |
| `stack_combo` | 80 | half best, half dyn | 25 | -0.27 % | registry.py still calls it "the testnet account and the mainnet pilot run it" (S13) |
| `stack_core` | 109 | A1 at paper | 6 | +3.23 % (1 day) | |
| `stack_max_1k` | 69 | retired 2026-11-20 | - | - | |
| `crypto_book` | (MASTER_PLAN) | xs_carry + xs_mom + ts_trend on HL ranks | journal | $102,605 from $100k | Registry FUNDED (paper). Cluster 42 warns it ranks on HL funding, where the idea scored 0.07 |

## C. Forward-scored and CANDIDATE books, and their promotion rules

"P0" = probability that a book with **no edge** passes the bar, simulated in this audit at the book's forward sd (S07). Days are the
snapshot's stored rows.

| Book(s) | Cluster | Fwd from | Rows | Return | Verdict rule (code) | Counts rows or calendar? | P0 | Issue |
|---|---|---|---|---|---|---|---|---|
| hl_core | 51 | 11-05 | 16 | +3.47 % | `verdict_core`: 12 wk, ann >= 4 %, DD < 10 %, worst > -3 % (hl_shadow.py:714) | rows | **0.37** | weak bar |
| core_turbo_20/30 | 54 | 11-05 | 16 | +6.9 / +10.5 % | `verdict_turbo`: 12 wk, ann >= 4 %, DD < 25 % | rows | **0.44** | the "3x" evidence |
| binance_carry | 43-45 | 11-05 | 16 | +1.95 % | `verdict_carry`: 52 wk, weekly t >= 2 | rows (weekly) | about 0.02 | sound; note t 9.57 at 3 weeks is meaningless |
| floor_carry, hype_carry | 44, 50 | 11-05 | 16 | +0.10 / +0.16 % | 12 wk, total > 0 (yield >= 4 %) | rows | 0.5 / 0.3 | |
| rotation_calm | 50 | 11-05 | 16 | **-12.0 %** | yield; FAILED (worst day < -1 %) | rows | - | **-12.25 % on 2026-11-20 alone**, unexplained; the stored day is permanent (S10) |
| multi_10/20/30, pm_core_* (14 variants), unlock_hl, unlock_30_hl, xs_ml_net | 58, 61, 98, 126, 141, 148, 150-169, 78 | 11-07 | 14 | -2.6 .. +7.4 % | yield/core-style | rows | 0.3-0.5 | 14 correlated variants: a family-wise view is needed (QUANT_SWEEP) |
| weekend_fade, weekend_nh, multi_fade_*, full_stack_* (13), stack_guard, night_fade, overnight, xyz_carry, xyz_crowd, dex_gap, twin_gap, lever_gap, premium_fade | 62-74, 98 | 11-07 | 10-13 | -9.3 .. +4.8 % | xyz_shadow.verdict: Sharpe > 0.5, total > 0 at 12/26 wk | **calendar** | **0.41 / 0.36** | QUANT_SWEEP's "about one false CANDIDATE" of 8 is about three |
| xa_pairs(_gated), twin_gated, lever_gated, twin_tape/maker/tight | 254-260 | 11-16 | 4 | -1.2 .. +0.3 % | statarb_shadow.verdict: same, 12 wk | **calendar** | 0.41 | |
| combo_lock_25/40, combo_ratchet_40 | 261-263 | 11-19 | 2 | -0.4 .. -0.6 % | profit_lock.verdict: same, 12 wk, must beat stack_combo | **calendar** | < 0.41 | |
| bayes_band, chassis x2, superatr x2, lab_* x5, lab_blend | 214-235 | 11-09 | 0-12 | 0 .. +8.5 % | estate: 26 wk (calendar), Sharpe >= 0.75 and above the random control's p95 | calendar, with a control | low (control) | superatr_breadth stores no day while trades stay open (by design) |
| ma50_trend | 264 | 11-19 | 2 | 0 % | 26 wk | calendar | - | N=50 picked after looking (QUANT_SWEEP) |
| macro_shadow | 33 | 11-05 | 15 | -1.37 % | 52 wk, weekly t >= 2 | rows | about 0.02 | sound |
| copy_book / copy_random | 284 | not started | 0 | - | 8 wk calendar, t >= 2, **n > 1** | **calendar** | **0.15 on 2 days** | **fixed (S05)**: no verdict under 90 % coverage |
| whale_exit | 281 | 11-20 | - | - | 12 wk, `len(b) >= 2` events, t >= 2 | calendar plus 2 events | 0.15 on 2 events | drafted (S07, S19) |
| alloc_shadow | 283 | 11-20 | logged | - | 8 wk of scored days (`len(days)/7`) | rows | - | sound on count |
| outcome_taker | 70 | 11-13 | positions | - | t >= 3.9 at checkpoints | positions | 0.28 (QUANT_SWEEP, shared outcomes) | registered, flagged |
| tape_lab, fwd_desk cells, desk books, xyz_orb | 42, 43, 46-48, 56, 60, 64 | 11-11+ | - | - | t >= 3.9 at 28/56/112/182 | rows | Student-t(27) tail 6.0x the normal (verified) | app "ready" notice at 28 days and any positive return (S09) |
| holiday_fade, vol_band_matched, crowd_gate, lockup_short | 302, 297, 298, 296 | forward | - | - | each its own; verdict line fixed (S08) | - | - | |
| llm_desk, committee | 292, 36 | off by default | - | - | t on calls against a random call | - | - | No route to orders (verified, section 8) |
| carry_timing forward | 303 | not wired | - | - | 52 wk, verdict_carry, above Monday | - | - | Holdout opened 2026-11-21 and **failed** (DD 10.11 %), confounded by the throttle path (S03) |

## D. Registered, not yet run or waiting for data

`cross_venue` (270, no venue data), `funding_exits` (287, opens only after 270), `oracle_lead` (275), `dex_twins` (276), `leadlag_mm` (273),
`venue_twins` (272), `xyz_mm` (274), `outcome_basis` (285), `delist_peers` (286), `meme_perps` (288), `vol_premium` (289, a proxy), `factor_loop`
(291, no factor scored), `maker_46_243` (293), `lockup_short` (296, 0 events), `vol_band_matched` (297), `crowd_gate` (298), `holiday_fade`
(302, refuses until 15 closures). cap_study (119) has development failing everywhere and no cap chosen, so its holdout stays locked.

## E. Failed and retired: sample checked for "was the failure real?"

The full list is `docs/pending/autopsy_inventory.md`: 131 rows, 192 cluster numbers, shared engines audited. Sampled here:

| Cluster | Result as recorded | Checked | Real? |
|---|---|---|---|
| 132 `carry_timing` | holdout fails on max DD 10.11 % vs 10 % only; Sharpe 1.18 vs Monday 1.14 | `reports/carry_timing_holdout.json`: throttled 324/324 days; gross 1.035 against Monday's 0.679 | Real as registered, but **the bar measured inherited leverage** (S03). The 1x sleeves read 2.18 vs 1.91. The seven-vs-Monday paired t is 0.76 (and overstated by overlapping weekly holds). No evidence either way. |
| 295 `statarb_band` | passes development 0.82, fails holdout -2.33 | `apex/statarb_band.py` | Real (deeply negative). Its report said "PASSES DEVELOPMENT" after the fail (**fixed, S08**). The holdout "controls" were never run (`judge(..., 0)`), so its 0.00s are not a control. `trades` 31,446 is the whole-sample count, repeated in both periods (S20). |
| 282 `cap_switch` | development FAIL, t 1.13 | `apex/cap_switch.py` | Real. But its holdout could be read without a development pass or a record (**fixed, S12**). The 4h-to-1h and 8h-to-1h switches (n = 9, 2) are too few to say anything. |
| 50 `rotation_calm` (fwd) | FAILED forward | snapshot record | **Unexplained, so not yet evidence.** One day of -12.25 % (2026-11-20) on a hedged book of five legs at 1/7.5 of capital each needs one leg's spot-less-perp return to be about -92 %. The margin model's liquidation charge is at most 0.7 % a leg. Either a bad spot price, a spot-market switch in `spot_markets` (the most-traded USDC pair is re-picked every run, with no identity check), or a real basis blow-up on a thin pair (S10). The sweep's fix of 2026-11-21 also says the earlier days are understated. |
| 191 `net_band_wide` | fails holdout at $1M, 1.86 against base 1.87 | HL_EDGE 28 table | Real and immaterial. The narrower band (190) passed. |
| 87 `statarb_slow` | dev exactly 0.75, the bar | | Real. Its follow-up 295 failed hard. |
| 249 `vol_managed_band` | max DD -20.3 % vs -19.6 % | | Real; re-registered as 297 (forward, matched risk). |
| 130 `carry_daily` | 1.49 vs `carry_wide` 1.60 (must-beat) | same-day signal | Real on the same-day signal. **Worth a fresh forward test on the live late signal**: idea 7, `docs/pending/audit_carry_glide_late.md`. |
| 105-107, 121, 123, 129, 143-146 (carry variants) | failed must-beat against same-day carry | `hl_plus`, `hl_size`, `hl_angles` build the unshifted signal | Real on the same-day signal; **not informative for the live form** (S04). |
| 128 `event_blacklist` | 1.583 vs control 1.580 | `event_blacklist.py:166` unshifted | Real; on the same-day `carry_cap`, not the live book (S04). |
| 241 `hour_season` | BUG A found and fixed by the autopsy | autopsy_amendments | Re-run development only (2026-11-21). |
| 99, 101, 104, 142 | holdouts cross the volume seam (BUG B) | autopsy | Holdout figures amended in HL_EDGE; the verdicts stand. |

**Worth a fresh, properly registered test** (no historical date is clean for any of them): `carry_daily` on the late signal (idea 7); the
weekend fade on the openable subset (idea 5); `rotation_calm`'s forward record after the 2026-11-20 day is explained (S10).
