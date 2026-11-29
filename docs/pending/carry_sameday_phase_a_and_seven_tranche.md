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
