# Registration: `carry_timing`, the live carry book rebalanced as seven 1/7 tranches, one each weekday, instead of all on Monday (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21, before any run of this rule on real data. The cloud has no data, so nothing here has been run on it. Code: `apex/carry_timing.py`
(`python -m apex.carry_timing run [--open-holdout]`), tests `tests/test_carry_timing.py` (synthetic data only). `apex/cap_study.py` gained optional
`days` and `w` arguments on `carry_book` and `prepare`. Their defaults are the Monday book, so cap_study's own runs are unchanged (tested).

## What it tests

Whether the carry leg as it trades live does better when it is rebalanced a seventh at a time on every weekday rather than all at once on Monday.
The signal, its lag, the universe, the sizing, the costs and the limits stay the same.

Why now: cap_study (HL_EDGE 119, "the loss is real") found the live form had a development Sharpe of about 0.01 on 2024-02-01..2025-11-10. The live
form is Binance funding over 7 days, known a day late (`hl_shadow.refresh_carry`: `known = B.rolling(7, min_periods=5).sum().shift(1)`), traded on
Monday, so the signal ends on Sunday. A later look by rebalance weekday gave Mon 0.01, Tue 1.42, Wed 1.24, Thu 1.14, Fri 0.84, Sat 0.26, Sun 0.14, and
0.80 for all seven staggered. **That look was chosen after seeing the data and is not evidence.** This registration tests only all seven at a seventh
each. Tuesday, or any other single best day, is **not** tested: picking it would be the choice made after looking. If this fails, no single weekday is
tried on these dates afterwards.

## The rule

Both books are cap_study's `stack_core` carry leg, replayed one decision a day through `cap_study.prepare` and `cap_study.simulate`. Only the
rebalance weekdays differ.

- **Signal.** `cap_study.carry_signal`: minus the sum of Binance daily funding over days t-7..t-1 for the decision at day t's close. It is exactly
  live's one-day lag, not zero days and not two (tested).
- **Weights.** `hl_shadow.carry_weights`: top and bottom third of the 50 largest at the live 5e5 floor, inverse 30-day vol, the forward delisting rule.
  - Monday (the live form): `days=(0,)`.
  - **Seven tranches (the rule): `days=(0, 1, 2, 3, 4, 5, 6)`.** Each tranche is the full target computed at its own weekday's close, held until that
    weekday comes round again, at a seventh of the book. On any day only that day's tranche is refreshed.
- **Sizing.** `hl_shadow.sleeve_scale` (10 % vol on the sleeve's own causal 90-day record, as live). Each book is scaled on its own record by the same
  rule. Then core_targets' 0.5 and stack_targets' 2, times `MAINNET_CORE_CARRY_MULT` 3 and `dynamic.throttle`'s rule, max(0, 1 - drawdown / 25 %), on
  the book's own simulated equity.
- **Limits.** `desk/risk.review` with the pilot's limits: 2x gross, 4x turnover, a **5 % coin cap**. That was `mainnet.MAX_COIN` on 2026-11-21, and it
  is fixed here, so a later change of the live cap does not move the test. A cycle over the turnover limit is held.
- **What is left out.** No bayes_band, hedge or weekend fade: this is the carry leg alone, so the throttle reads the carry leg's equity.
- **Accounting and costs.** A weight decided at day t's close earns t+1's close-to-close return less t+1's Hyperliquid funding. Each day's trade from
  the drifted weights to the targets is charged per coin: taker 4.5 bp plus 2 bp (ten largest) or 6 bp. Only the day's own tranche changes its target,
  so each tranche's refresh is charged in full on its own day (tested). A coin whose price stops is closed at its last price plus 6 bp.

## The control

The same book, rebalanced in full once a week on a weekday drawn at random for each week. It has Monday's turnover profile, at random weekdays.
**20 draws, seed 20261121.** Each week's day is drawn from (seed, draw, that week's Monday) alone, never from data, so the dates loaded cannot steer it
(tested). Reported beside it: the share of draws that Monday beats.

## What development is here

2024-02-01..2025-11-10 was looked at for exactly this question, so **it decides nothing**. `python -m apex.carry_timing run` prints it labelled
NOT EVIDENCE.

Its one use is a build check. The Monday sleeve at 1x, before vol targeting (`cap_study.sleeve_net`), must reproduce the investigation's development
Sharpe of 0.01 within 0.03. That shows the data and the code path are the ones the investigation read. If it does not, `--open-holdout` refuses and
records nothing. The seven-tranche sleeve's 0.80 and the single-weekday table are printed beside the investigation's figures, for comparison only.

## The holdout, and which dates are clean

**No historical date is clean for this question.**

- **Development (2024-02-01..2025-11-10)** has been looked at for this question.
- **cap_study's holdout (2025-11-11..2026-09-30, 324 days)** has never been opened through cap_study. These dates were seen for this carry signal:
  - cluster 42's holdout (`binance_carry` from 2025-07);
  - clusters 43 and 45 (2026-04-04..2026-09-30). Cluster 45 included the live form, rebuilt and one day late, on Mondays: Sharpe 2.16;
  - cluster 98's weekday table and seven-weekday stagger on 2025-01..2026-09, with the same-day signal (Monday 1.15, all seven 1.57);
  - the investigation's whole-record figure for the live Monday form (0.69 over 2024-01..2026-09, vol-targeted 1.95 in 2026).

  What has not been computed on these dates is the comparison registered here: the seven-tranche live form against the Monday live form. Its
  ingredients are partly known, so a holdout pass is **weak evidence**.

The test therefore has two parts.

1. **The holdout, opened once.** `python -m apex.carry_timing run --open-holdout`:
   - It refuses unless the build check passed.
   - It refuses a second opening, and a refusal reads nothing of the holdout.
   - It writes `carry_timing <time>` to `reports/carry_timing_holdout_opened.txt` before the holdout is read.
   - The replay runs from 2024-02-01 so that the throttle and the vol scale have their whole path. It is scored on the holdout dates only, with
     drawdown measured from their own start.
   - The result goes to `reports/carry_timing.json` and is also kept in `reports/carry_timing_holdout.json`, which a later development run does not
     overwrite.

   Opening it uses cap_study's holdout dates for the carry leg. If cap_study is later rerun on a seven-tranche carry (the investigation's step 3),
   those dates are not clean for it, and its registration must say so.
2. **A forward paper record, the only clean test.** It starts on the first UTC day after the main agent switches it on, and that day is written in
   its first record. Earlier days are not counted, even though hl_shadow's re-simulation from cached prices could fill them.
   - **Books:** two 1x sleeves on `hl_shadow.refresh_carry`'s live inputs, scored by `hl_shadow.carry_score` (net of cost and funding): the
     seven-tranche `carry_weights(..., days=tuple(range(7)))` and the Monday `carry_weights(...)`.
   - **Related, but not this record:** hl_shadow's `pm_core_7` has carried the seven-weekday live-form carry since 2026-11-07, blended half and half
     with the HYPE sleeve.
   - **When it is read:** at 26 weeks it is read and decides nothing. At 52 weeks it decides.
   - **Decision bar:** the seven-tranche sleeve passes `hl_shadow.verdict_carry` (52+ weeks, weekly t >= 2, mean above zero, the bar of
     binance_carry's own forward record in HL_EDGE 5), and its Sharpe is above the Monday sleeve's over the same days.
   - **Not built here.** docs/pending/carry_timing_wiring.md gives the exact calls.

## The bar, on the holdout (fixed now)

The holdout passes only if all five conditions hold, on the primary books above:

1. the seven-tranche book's Sharpe (365) is above **0.5**, the repo's holdout survival bar (`hl_xyz.HOLD_SHARPE`);
2. its Sharpe is above the **Monday live form's** on the same dates;
3. its Sharpe is at or above the **random-weekday control's mean**;
4. its Sharpe is above **zero at double cost**;
5. its **max drawdown is within 10 %**, the pilot's own stop (`mainnet.DEFAULTS["max_dd"]`).

Reported, and not part of the pass:
- the paired daily difference, seven less Monday (bp a day, t, correlation);
- turnover and days held by the turnover limit;
- the 1x raw sleeves.

**Deflated Sharpe.** It is computed at `apex/trials.py`'s `REGISTRY_TRIALS` read at run time (302 once this is merged) with `hl_edge.FIRM_VAR_SR`,
and it is recorded with the trial count it used. The firm's gate is DSR above 0.90 (`PORTFOLIO_GATES`). On 324 days at 302 trials, that gate needs
a Sharpe of about **4.0** with normal returns: the expected maximum of 302 trials alone is 2.64. It is stated now that the gate is not expected to be
met. That is why the holdout can earn only paper, whatever it shows.

## What a pass would and would not justify

- **A holdout pass** justifies the forward paper record above, beside the Monday one, and nothing else.
- **A forward pass at 52 weeks** justifies a written proposal to the owner. It does not justify a change. Moving the live carry from Monday to seven
  tranches would touch:
  - `hl_shadow.refresh_carry` / `core_targets`, which feed `hl_core_targets.json`;
  - the testnet `stack_core` runner;
  - the mainnet pilot.

  It needs the owner's explicit go, and it ships OFF behind a flag first.
- **Nothing here** changes a live file, signal, weight or limit, or arms anything.
- **A fail** leaves the HL_EDGE 119 restatement standing: the live carry leg has no development evidence in its live form. It does not open a test of
  any single weekday on these dates.

## Weak points known now

- **One decision a day.** The Executioner's 0.3 % no-trade band and the $10 minimum are not modelled. The seven-tranche book trades every day in
  small pieces, so live it would skip more of its trades than the Monday book: its cost here is an upper bound, and its live tracking would differ.
- **The throttle** reads the carry leg's own equity, not the whole `stack_core` book with bayes_band.
- **The vol scale's fallback** (`hl_shadow.SLEEVE_SCALE` 3.46) applies to both books until a sleeve has 30 days of record, near the panel's start.
  `pm_core_7` uses `STAGGER_SCALE` 3.75 there. Whether any scored day falls inside those 30 days depends on the panel's first day, which was not read
  here.
- **324 days is short.** A single book's Sharpe has a standard error of about 1. The two books are highly correlated, so their difference is measured
  more tightly than either Sharpe, but condition 1 is still noisy.
- **The control** draws its days from a seeded generator. Twenty draws give its mean to within about a fifth of its spread.
- **Volume after the bulk stats end** (2026-04-03) is candle volume, as in cap_study, so the universe's floor is looser on part of the holdout.

## One cluster

One cluster, one trial. Trial count 301 at this writing (`apex/trials.py`). It goes to 302 when merged.

## Data on the PC

cap_study's, through `cap_study.load_history`:
- `data/hl/stats/*.parquet`
- `data/hl/d1/<coin>.parquet`
- `data/hl/funding_recent/<coin>.parquet`
- `data/universe/<COIN>USDT.parquet` (the Binance funding behind the signal)

The bayes_band bars in `data/lab` are loaded by that function but not used here.
