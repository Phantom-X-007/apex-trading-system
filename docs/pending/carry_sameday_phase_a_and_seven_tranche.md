# Pre-registration: `carry_sameday` (137) lag shortfall and Phase-A coverage gate, `carry_timing` (132) seven tranches at 1x, `bayes_band` x regime gates

Status: **written and committed 2026-11-29 before any real-data run of the three studies below.** Draft for the main agent (Lane A).
`docs/HL_EDGE.md` and `apex/trials.py` are not edited. Code: `apex/carry_sameday_and_glide_study.py`; tests:
`tests/test_carry_sameday_and_glide_study.py` (synthetic data only). Paper and shadow only: `PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`; no `apex.live`, network, key or order import, direct or through another module.

Source: `docs/APEX_MASTER_STRATEGY.md` 14C (Carry row: fixes (5), (2) and (6); bayes_band row: fix (6)) and Top 10 #1. Every constant
below is this file's. A constant in the code that differs from it is a bug in the code, not a choice.

Run: `python -m apex.carry_sameday_and_glide_study --run-local-data --root <checkout with data/>`. It writes one JSON report (default
`reports/carry_sameday_and_glide_study.json`, the path is printed) with a `snapshot_sha256` over its content without the run time.

## Why one file for three studies

All three are 14C fixes to books that already run (carry) or are already chosen (bayes_band). None of them is a new signal. Two are
measurements (Study 1 and the Phase-A gate) and add no trial. Studies 2 and 3 are trial clusters, written here so the main agent can merge
them into HL_EDGE with their counts.

## Definitions shared by the carry studies (1 and 2), copied from the code that runs live

The new module does not import `hl_shadow`, `hl_edge` or `cap_study`: they import `requests` and `apex.live`. It re-implements these
pure functions line for line, and the tests hold each copy equal to the original on synthetic panels:

- `universe(V, 50, 5e5)` = `hl_edge.universe`: 30-day mean dollar volume (min 10 days), rank <= 50 and >= 5e5; the ten largest pay 2 bp of
  slippage, the rest 6 bp.
- `balanced` = `hl_edge.balanced`: top third long, bottom third short, equal counts, flat below 15 names.
- `carry_weights(signal, P, V, days)` = `hl_shadow.carry_weights` with `delist_exit=True`: inverse 30-day vol (min 10), scaled so that
  `sum |w| x dvol = RISK_UNIT 0.01`, taken on the weekdays `days` and held until that weekday returns, the mean over `days`.
- `sleeve_net(w, P, V, F)` = `cap_study.sleeve_net`: `held = w.shift(1)` earns the next close-to-close return, less Hyperliquid funding on
  `held`, less `|dw| x (4.5 bp taker + 2/6 bp)` on the decision row, less 6 bp on a held coin whose price stops.
- `sleeve_scale` = `hl_shadow.sleeve_scale`: 10 % target vol on the sleeve's own causal 90-day record (min 30 days), clip 25, fallback 3.46.
- Signals. Same-day (137's form): `-B.rolling(7, min_periods=5).sum()` at day t's close, B the Binance funding summed by UTC day of the
  settlement (the 00:00 settlement belongs to the day it opens). Live form (one day late): the same `.shift(1)` (`cap_study.carry_signal`).

## Study 1: `carry_sameday` lag shortfall (a measurement; no trial; decides nothing)

**Question.** How much return does the live carry lose to (a) the one-day-late signal and (b) fills that land 6-26 h after the decision
close (S02), and therefore how many bp a year a same-day signal plus a decision-time server fill (Tokyo) would recover.

**Grid.** Signal lag L in {0 (same-day), 1 (live)} days x fill delay d in {0, 6, 12, 24} hours after the decision close (day t's close is
00:00 UTC of t+1). Schedules: Monday (the live form, primary) and seven tranches (reported). Every book is the 1x raw sleeve
(`carry_weights`, no vol scale, no lever, no throttle).

**Hourly accounting (panels 2 and 3).** On day t+1 the book holds the old weights from 00:00 to the fill at 00:00 + d and the new weights
from the fill to 24:00 (simple returns of each segment; d = 0 is exactly `sleeve_net`'s price term and d = 24 holds the old weights all
day). Hyperliquid's hourly settlements are bucketed by UTC day as `sleeve_net` does; a settlement at or after the fill is charged on the
new weights, one before it on the old. The trade `|w_new - w_old| x (4.5 + 2/6 bp)` is charged on the fill's day. A coin without a price
at a segment's end earns nothing in that segment (counted and reported).

**Panels (fixed now).**
1. `daily_top50`: cap_study's panel (Hyperliquid daily close and volume from `data/hl/stats` then `data/hl/d1` candles, Hyperliquid
   funding, Binance daily funding from `data/universe`), 2024-02-01..2026-09-30. Daily data only, so only d in {0, 24}: d = 24 is
   `held = w.shift(2)`.
2. `hl_native_1h`: Hyperliquid's own 1h closes and volume and hourly funding (`data/live_hl/<COIN>_1h.parquet`, `_funding.parquet`, 30
   coins), Binance funding signal from `data/funding/binance_<SYM>USDT*.parquet`. Scored 2026-05-15..2026-09-30 (a month after the HL file
   starts; the Binance funding file ends 2026-09-30).
3. `binance_1h_long`: Binance 1h closes and volume (`data/lab/build` 2024-25 then `data/lab/y2026_ext` 2026) for the coins present in
   both folders and in `data/funding` (a coin in only one folder would look delisted); Hyperliquid funding paid from
   `data/funding/hyperliquid_<COIN>.parquet`; Binance funding signal as panel 2. Scored 2024-02-01..2026-09-30.

**Outputs per cell.** Annual return (mean x 365), Sharpe (365), max drawdown, annual turnover. Against the cell (L0, 0h): the shortfall in
bp a year `(mean_0 - mean_cell) x 365 x 1e4` and the Newey-West t (lag 7) of the paired daily difference.
**Headline.** "Recovered by carry_sameday + Tokyo" = (L0, 0h) less (L1, d) for d in {6, 12, 24} on the Monday schedule, per panel: a
range, best to worst home-PC case. Panel 3 is the long-sample headline; panel 2 is the venue-exact cross-check; panel 1 is the registered
50-coin universe at day resolution.

**Honest limits written now.** The same-day carry and the live lag were both seen before (clusters 43-45, 51, 98; HL_EDGE 119), so the
size of the gap is measured on seen dates. Panels 2 and 3 use 19-30 coins, not the top 50. A measured gap is the value of the plumbing
fix on these dates; it is not evidence that the carry will earn.

## Phase-A coverage gate for `carry_sameday` (a measurement; no trial)

`evaluate_phase_a_coverage_gate` decides, deterministically, whether the recorded `predictedFundings` (`BinPerp`) record is complete
enough for the owner to be asked about the live switch. It returns exactly one of `READY_FOR_OWNER_LIVE_SWITCH`, `COLLECTING`, `BLOCKED`.
READY only asks the owner; it switches nothing.

**Input.** The recorder's Hyperliquid rows (`data/venues/funding/hyperliquid/<day>.jsonl.gz`); a read counts only if it carries a
Binance prediction (`bin_rate` and `bin_next_ms`, recorded from 2026-11-21). The frozen carry lists (`data/hl/live/carry_universes`).
Binance's settled rates (`data/funding_raw`) for the registered rank-correlation test.

**Window.** From the clock start to `as_of`. The clock starts at the first read that carries a Binance prediction and **restarts at the
first read after any gap of more than 2 h between consecutive reads** (an outage voids the clean streak; it never shortens the 28 days).
The full record without restarts is reported beside it.

**Conditions (all Decimal, from integer counts).**
- C1 capture completeness: UTC hours in the window with at least one read / hours in the window `>= 0.95` (judged once the window holds
  24 hours; COLLECTING before).
- C2 staleness: zero gaps `> 2 h` between consecutive reads inside the window, and `as_of - last read <= 2 h` (else the recorder is down).
- C3 forward days: at least **28** complete UTC days in the window (`paper_ideas.PHASE_A_DAYS`).
- C4 coin-universe overlap: on each window day with a frozen list, the share of the list's Binance-listed coins (Binance-listed from the
  archive's own symbol list in `data/funding_raw`, independent of the recorder) that have a complete predicted day
  (`paper_ideas.predicted_daily`'s rule: the last read within 2 h before each settlement, every settlement of the day present). Mean over
  the window `>= 0.90` (`paper_ideas.PHASE_A_COVER`). The registered phase-A coverage (all list coins in the denominator, as
  `paper_ideas.phase_a` computes it) is reported beside it.
- C5 the registered phase A itself (`audit_carry_sameday.md`, `paper_ideas.phase_a`): rank correlation `>= 0.95` between predicted and
  settled 7-day sums on each of the first 28 compared days, coverage `>= 0.90`. PASS needed; WAITING while the archive has not published
  the window's settlements.

**Status.** BLOCKED if an input is invalid (non-finite rate, unsorted or duplicate reads, naive/aware clock mix), or C1, C2 or C4 fails, or
C5 is FAIL. Otherwise COLLECTING while C3 is short or C5 is WAITING. Otherwise READY_FOR_OWNER_LIVE_SWITCH.

## Study 2: `carry_timing` (132) seven tranches, re-registered at 1x (one cluster, one trial; forward-only verdict)

**Why.** 132's holdout failed only on drawdown (10.11 % against 10 %), and that drawdown came from the inherited lever:
`MAINNET_CORE_CARRY_MULT` 3 and the 25 % throttle, gross 1.035 against Monday's 0.679 (STRATEGY_TABLE, S03). 14C: re-register the
seven-tranche form at 1x, fresh, forward-only.

**Books (132's rule, only the lever removed).** Signal: the live form (one day late). Weights: `carry_weights(days=(0,))` (Monday) and
`carry_weights(days=(0,...,6))` (seven tranches, each a seventh, refreshed on its own weekday). Data: cap_study's panel (Study 1 panel 1).
- `raw_1x`: the 1x raw sleeve, `sleeve_net`. It is the forward registration's book (132: "two 1x sleeves ... scored by carry_score").
- `vt_1x` (**primary for the bar**): `raw_1x x sleeve_scale` on the book's own record: 10 % vol, multiplier 1 (core_targets 0.5 x
  stack_targets 2), **no 3x, no throttle**. The 5 % coin cap and 2x gross are not modelled; the largest coin weight, the mean gross and the
  days a 5 % cap would bind are reported.

**Costs.** Primary: 4.5 bp taker + 2/6 bp. Sensitivities: double cost; maker 1.5 bp flat with no slippage (optimistic: every rebalance
filled passively).
**Control.** 132's: the full target rebalanced once a week on a weekday drawn from (seed 20261121, draw, the week's Monday), 20 draws.
**Turnover.** Annual `sum |dw|` on the raw weights, the largest single day, and the share of days that trade, seven against Monday.

**Periods.**
- Development 2024-02-01..2025-11-10 **was looked at for this question** (132's weekday table: 1x raw Monday 0.01, seven 0.80). It is
  NOT EVIDENCE. Build check: the re-implementation must reproduce `reports/carry_timing.json`'s development `sleeve_1x_raw_sharpe`,
  Monday 0.010 and seven 0.799, each within 0.03. If it does not, nothing else in Study 2 is read.
- The dev bar (fixed now, on `vt_1x`, primary costs): (1) seven Sharpe > 0.5; (2) seven > Monday; (3) seven >= the control mean;
  (4) seven at double cost > 0; (5) seven max drawdown <= 10 %. And the `prefix_sha256` proof passes.
- Holdout 2025-11-11..2026-09-30 **was opened on 2026-11-21 for 132** and is not clean for this registration. It stays locked unless the
  build check and the dev bar both pass; then it is read **once** (marker `reports/carry_sameday_and_glide_holdout_opened.txt`, written
  before the read; a second opening is refused) and labelled DIAGNOSTIC: it can describe the 1x drawdown, it can pass nothing.
- **The verdict is forward-only.** The record starts on the first UTC day after the main agent switches it on (two 1x sleeves on
  `hl_shadow.refresh_carry`'s live inputs, seven against Monday, wiring in `docs/pending/carry_timing_wiring.md`). Read at 26 weeks
  (decides nothing); decide on the first 364 scored days: `hl_shadow.verdict_carry` CANDIDATE (weekly t >= 2, mean > 0), Sharpe above the
  Monday sleeve's, and max drawdown of the `vt_1x` form <= 10 %. Not wired by this PR.

DSR at `apex/trials.py REGISTRY_TRIALS` read at run time, variance `0.91^2/365` (`hl_edge.FIRM_VAR_SR`); firm gate 0.90; not expected to be
met on 324 days.

## Study 3: `bayes_band` x causal regime gates (one cluster, three trials)

**Why.** bayes_band is 0.91 over 2020-26 but **2025 at -0.53**, and its mode was picked with 2026 in view. 14C (6): couple it with the
BTC-MA200 regime gate and S3 session timing for entries.

**The book (unchanged).** `bayes_band_audit`'s base design: band_vt on 4h bars, posterior lengths 30/60/120 at equal weight, TARGET_VOL
0.40, MAX_W 2, sticky drift 0.25, enter > 0.6 / < 0.4, exit 0.5, fill at the next 4h open, 4.5 bp a side, Binance funding; the book is the
mean over every (coin, length) slot. Universes: `data/lab/test` (2020-23, 14 coins), `data/lab/build` (2024-25, 31), `data/lab/y2026`
(2026, 20, warmed on build from 2025-10-01), `data/lab/fresh2020` (2020-23, 20 other coins, reported). Build check: the ungated book must
reproduce `reports/bayes_band_audit_236.json` `reproduce` Sharpes (build 0.465, test 1.067, y2026 1.015, fresh 1.195) within 0.02.

**The gates (fixed now; each decides from data before the bar it acts on).**
- G1 `btc_ma200`: BTC's UTC daily close (`regime_gate.BTC_SOURCES`) above its 200-day simple mean, known at that close and applied to
  every bar of the next UTC day. Off: the whole book is flat (cash).
- G2 `vol_throttle`: BTC's 30-day realised vol of daily closes against the median of its last 365 values (min 180), `regime_gate`'s vol
  definition. Every wanted weight is multiplied by `min(1, median / vol)` from the next UTC day.
- G3 `s3_us_entry`: S3's `us_13_21_utc` session. A new position (from flat, or the new side of a flip) is filled only at a 4h bar that
  opens at 12:00 or 16:00 UTC (the two bars covering 13-21 UTC); a blocked entry waits for the next such bar if still wanted. Exits,
  reductions and same-side resizes are never blocked. Chosen for depth of book, not from any bayes_band result.
- G1 and G2 act on the wanted weight before the sticky 25 % rule, so the gated book obeys the same no-small-drift rule; G3 acts on the
  sticky series.
- Until a gate's inputs are warm (G1: 200 daily closes; G2: 180 vol values) it does not act, so the gated and ungated books are the same
  there. A non-finite gate input on a warm day turns G1 off and sets G2's multiplier to 0 (fail closed).

**Periods.** Development 2020-01-01..2024-12-31 (test, then build's 2024). Check year 2025 (build): the year to cure, already seen
ungated. 2026 (y2026) was seen when the mode was picked: reported only. fresh2020: robustness, reported.
Disclosed: cluster 236 already split bayes_band's P&L by BTC above or below its 200-day EMA on test, fresh and y2026, so G1's direction
was partly seen. Hence the control below.

**Controls.** G1 and G2: the same gate series rotated in time by a random offset of at least 30 days (40 draws, seed 20261129), which keeps
its on-share and persistence. G3: all 15 choices of two of the six 4h fill hours (exhaustive).

**Bar, per gate (fixed now), all of:**
1. development Sharpe above the ungated book's development Sharpe;
2. development max drawdown no deeper than the ungated book's;
3. 2025 Sharpe above 0 and above the ungated book's 2025 Sharpe;
4. development Sharpe above the control's 95th percentile (G3: the US pair ranks first of 15);
5. development Sharpe at double cost above 0.

No gate is chosen among the three; each passes or fails alone. A pass earns a forward paper registration and nothing else. DSR at
`REGISTRY_TRIALS` with `FIRM_VAR_SR` is reported. The ungated book's verdict is not revisited.

## Causality proof and snapshot (every study)

`prefix_sha256`: each study's decision series is computed on the real inputs and again on a copy whose every input after a cut row is
permuted in time; the SHA-256 of the decisions up to the cut must be equal (and the full-length hashes must differ, so the proof is not
vacuous). Study 1/2: the daily weights. Study 3: every slot's gated weight. Phase-A gate: the gate's output at `as_of` with reads after
`as_of` permuted or appended. A failed proof stops that study's scoring.
`snapshot_sha256`: SHA-256 of the canonical JSON of the report without its run time. All coverage counts, gate ratios and summary
metrics are written as `decimal.Decimal` strings; floats are used only inside the research statistics.

## Trials

Studies 1 and the gate: none. Study 2: one cluster, one trial. Study 3: one cluster, three trials. At this writing `REGISTRY_TRIALS = 320`;
on merge the main agent raises it to 324 in HL_EDGE and `apex/trials.py` (not touched here).

## What a pass would and would not justify

- Study 1 justifies nothing on its own; it sizes the plumbing fix in bp a year for the owner's server and same-day decision.
- The gate's READY asks the owner; the live switch stays the owner's, behind a flag that ships OFF.
- Study 2 earns at most the forward record above; no live change without the owner's go.
- Study 3 earns at most a forward paper registration per passing gate.

## Results on the real local data (recorded after the run; nothing above was changed)

Run 2026-11-29, `as_of` 2026-11-29 13:27:04 UTC, `python apex/carry_sameday_and_glide_study.py --run-local-data --root <PC checkout>`,
`REGISTRY_TRIALS` 320, `snapshot_sha256` `29de5b0f62d0f41488581d4edaabfd99f8ac194852159aad9a4ffec2b2c087cb`. Every `prefix_sha256`
proof passed (Study 1 on all three panels, the gate, Study 2, Study 3). Both build checks reproduced the saved figures. A smoke run of
each study before this one (Study 2 with the holdout read disabled) gave the same numbers.

### Study 1: lag shortfall (a measurement; decides nothing)

Monday schedule (the live form), 1x raw sleeve. "Recovered" = (same-day, 0 h) less (live lag, +d h), in bp a year, NW t lag 7.

| Panel | Days | Same-day 0 h SR | Live 0 h SR | Live +24 h SR | Signal lag alone | Recovered vs +6 h / +12 h / +24 h |
|---|---|---|---|---|---|---|
| `daily_top50` (cap_study panel, top 50, 2024-02-01..2026-09-30) | 973 | 1.39 (4.2 %/yr) | 0.68 | 0.99 | **218 bp (t 2.82)** | - / - / 125 bp (t 1.31) |
| `binance_1h_long` (19 coins) | 973 | 1.45 (6.6 %/yr) | 1.17 | 0.88 | 130 bp (t 1.00) | 109 (t 0.83) / 100 (t 0.71) / 250 (t 1.13) |
| `hl_native_1h` (30 coins, 2026-05-15..09-30) | 139 | 3.09 | 2.53 | 2.38 | 290 bp (t 0.72) | 238 (t 0.58) / 218 (t 0.49) / 368 (t 0.78) |

- The live form's 0.68 on `daily_top50` reproduces the recorded whole-period live-form 0.69 (STRATEGY_TABLE).
- **The signal lag is the cost; the fill hour mostly is not.** The one-day-late signal costs 130-290 bp a year on the Monday book, and
  only on the registered 50-coin panel is it individually significant (t 2.82). The fill-delay part, live 0 h to live +d h, changes sign:
  -21/-29/+120 bp (+6/+12/+24 h, long panel), -52/-72/+78 bp (HL-native), -93 bp (+24 h, daily). A 6-12 h late fill did not cost on these
  dates. A full day late cost 78-120 bp on both hourly panels.
- Seven tranches are less exposed: recovered 66/57/105 bp (t 1.49/1.09/1.50) on the long panel, 50 bp (t 1.00) on `daily_top50`, and
  -25/-43/+7 bp (t ~0) on the 139 HL-native days.
- Missing-price coin segments: 12-48 per cell on the long panel (973 days x 19 coins), 19-26 on HL-native (139 days x 30 coins). They
  earn nothing, as registered.
- Reading: a same-day signal plus a decision-time fill recovers roughly 100-370 bp a year on the live Monday book on these (seen) dates.
  The one component with t > 2 is the signal lag, which is the `carry_sameday` fix. The server matters mostly because the recorder
  needs to be always on (next section), not because of the fill hour.

### Phase-A coverage gate

- **Primary (clock restarted after the last outage): `COLLECTING`.** The window runs from 2026-11-29 09:47:34, after the outage from
  2026-11-27 07:18:44 to 2026-11-29 09:47:34: 5 reads, under 24 hours (C1 not yet judged), 0 of 28 forward days, no full list day, and
  the registered phase A is WAITING.
- **Full record, no restart: `BLOCKED`.** 75 reads from 2026-11-21 06:23:41 to 2026-11-29 13:17:13. Hourly capture is 74 of 199 hours
  = 0.3719 (bar 0.95). There are **9 gaps over 2 h**, one every night plus the 2026-11-28 outage (`_runs` shows `ConnectionError` to
  both venues). Coin-universe overlap is **0** on all 7 full list days (209 coins of the lists and predictions are on Binance's
  archive), and the registered all-coin coverage is 0.
- Why the overlap is 0: reads only happen between about 01:00 and 14:30 UTC, the hours the PC is on. So the 2-hour windows before
  Binance's 16:00 and 00:00 UTC settlements are never read, and no coin ever has a complete predicted day.
- Registered phase A: WAITING. Binance's settled archive (`data/funding_raw`) ends 2026-10-31 20:00, so no prediction can be compared
  yet (0 settlements compared).
- **Reading: this gate cannot reach READY while the recorder runs on the home PC.** On this record the registered phase A would also
  fail its 0.90 coverage once it has 28 compared days. The 28-day clock needs an always-on recorder (the Tokyo server, 14C #1) before
  the live switch can even be put to the owner.

### Study 2: seven tranches at 1x (NOT EVIDENCE on development; the verdict stays forward-only)

- Build check: OK. 1x raw development Sharpe: Monday 0.0096 (expected 0.010), seven 0.7991 (expected 0.799).
- Development, 2024-02-01..2025-11-10 (649 days), `vt_1x`:

  | Book | Sharpe | Annual | Max DD | Double cost | Maker 1.5 bp | DSR@320 |
  |---|---|---|---|---|---|---|
  | seven | 0.91 | 9.3 % | 12.8 % | 0.58 | 1.19 | 0.010 |
  | Monday | 0.04 | 0.4 % | 14.9 % | -0.27 | 0.29 | 0.000 |

  Control (20 random weekdays): mean 0.75, sd 0.42; Monday is below all 20 draws. Raw 1x: seven 0.80 (DD 3.3 %), Monday 0.01 (DD 4.3 %).
  Paired seven less Monday (`vt_1x`): 2.45 bp a day, NW t 2.28. This is development, chosen after looking.
- **Dev bar: 4 of 5. It FAILS on drawdown: 12.8 % against 10 %.** Sharpe > 0.5, > Monday, >= control mean and > 0 at double cost all hold.
  **The 132 holdout stays locked: not read, no marker written.**
- Turnover: annual seven / Monday = **1.016**, so no annual reduction. The largest single day is **1/7** of Monday's (0.046 against 0.322).
  The seven-tranche book trades every day; the Monday book trades on 14.5 % of days.
- Not modelled, as registered: `vt_1x` holds up to 24.6 % in one coin, so the pilot's 5 % coin cap would bind on 362 of 649 days (mean
  gross 0.72). The capped book's drawdown would differ.
- Reading: removing the 3x lever and the throttle does not bring the seven-tranche book inside the 10 % drawdown bar at the 10 %
  vol-targeted 1x sizing on development. The raw sleeve (gross 0.18) stays far inside it. The forward-only record of the registration is
  the only remaining test; it is not wired here.

### Study 3: bayes_band x regime gates (one cluster, three trials)

- Build check: OK. The ungated book gives build 0.4653, test 1.0675, y2026 1.0154, fresh 1.1948 (expected 0.465, 1.067, 1.015, 1.195),
  and its 2025 is -0.53, the recorded figure.

| Book | Dev 2020-24 SR (max DD) | 2025 SR | 2026 SR (seen) | fresh 2020-23 | Control | Bar |
|---|---|---|---|---|---|---|
| ungated | 1.14 (19.6 %) | -0.53 | 1.02 | 1.19 | - | - |
| G1 `btc_ma200` | **1.31** (20.5 %) | -0.27 | 0.97 (DD 5.4 %) | 1.42 | p95 1.23 (mean 0.91): beaten | **FAIL** (DD deeper; 2025 < 0) |
| G2 `vol_throttle` | 1.11 (18.1 %) | -0.48 | 1.57 | 1.11 | p95 1.20: not beaten | **FAIL** (dev below ungated; 2025; control) |
| G3 `s3_us_entry` | 1.08 (20.4 %) | -0.57 | 0.90 | 1.14 | US pair 12th of 15 | **FAIL** (dev; DD; 2025; control) |

- By year, ungated / G1: 2020 1.27/1.27, 2021 1.36/1.68, 2022 0.43/0.00 (G1 flat all year), 2023 1.21/1.14, 2024 1.53/2.07,
  2025 -0.53/-0.27, 2026 1.02/0.97. G1 is on for 58.9 % of warm days. G2's mean multiplier is 0.91.
- Dev DSR@320: G1 0.0006, G2 0.0002, G3 0.0001.
- **Reading: no causal gate cures 2025.** G1 is the only one with a development edge beyond its own rotated control, and it fails the
  registered drawdown and 2025 conditions. Per the registration no gate earns a forward record, and no further gate variant is tried
  on these dates.

### Trials

Unchanged from above: Study 2 one trial, Study 3 three trials. For the main agent: 320 to 324 on merge (HL_EDGE and `apex/trials.py`
are not touched here).
