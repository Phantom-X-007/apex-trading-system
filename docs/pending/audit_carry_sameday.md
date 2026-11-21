# DRAFT registration: `carry_sameday`, the live carry fed the same-day Binance funding through Hyperliquid's own `predictedFundings` reply

Status: **draft from the audit of 2026-11-21 (docs/audit/parts/strategies.md, idea 1). Not registered, not run, no trial counted.** The main
agent merges it into HL_EDGE and raises the count if the owner wants it.

## Why

- cap_study (HL_EDGE 119) found the carry leg as it trades live has no development evidence. The live signal is Binance funding over 7 days
  **known one day late** (`hl_shadow.refresh_carry`: `known = B.rolling(7, min_periods=5).sum().shift(1)`), because the PC cannot reach
  Binance's live API. It rebuilds the rate from the premium files, which appear a day later.
- The registered carry record (clusters 43-45, 51) used the **same-day** signal: the three settlements of day t, all settled by t+1 00:00.
  That signal is the only one with development evidence, and nothing here could read it live.
- Hyperliquid's own info API already answers it. `{"type": "predictedFundings"}` returns, per coin, `HlPerp`, `BinPerp` and `BybitPerp`
  entries. `apex/venue_recorder.read_hyperliquid` (venue_recorder.py:150-163) already calls it every pass and throws the `BinPerp` entry away
  ("only Hyperliquid's own is this venue's", line 157). The source is not DNS-filtered and not the Binance archive.
- Not dead in HL_EDGE: no study has used an observable same-day Binance rate. `venue_blend` (125, the mean of Binance and HL funding) and
  `carry_fill` (129, HL funding for coins Binance lacks) both failed, but both kept Binance's own same-day rate as the reference. This test
  keeps it too and changes only how it is observed.

## Mechanism and counterparty

The same as the registered carry. Leveraged traders pay to hold crowded positions on Binance, and the crowded coins then mean-revert in
price. The stress replay (reports/stress_committee_20261121T011026Z.md, "where the money comes from") puts most of the carry's return in the
long leg's price (+23 % a year) rather than in funding (+5.5 %). A day of staleness matters because crowding unwinds within days.

## Data

- **Have:** the carry panel (data/hl/live), the Binance archive (data/universe, funding_raw) and the premium cache.
- **Need:** a recorder change, shipped in SHADOW. `read_hyperliquid` also appends each `BinPerp` and `BybitPerp` entry (rate,
  `nextFundingTime`, `fundingIntervalHours`, read time) to its own file, `data/venues/hl_predicted/<day>.jsonl`. Nothing reads it to trade.

## The rule

**Phase A, a measurement with no trial, 28 days.** For each coin and each Binance settlement S, take the last `BinPerp` prediction read
before S and compare it with the settled rate (Binance archive, `funding_raw`, read when published).

- Report the correlation, the mean absolute error and the coverage by coin and by funding interval (8h and 4h coins apart).
- Also report the day-level 7-day sum that the carry ranks on, set against the settled sum and against the current premium rebuild.
- **Gate to phase B:** a rank correlation of at least 0.95 between the predicted and settled 7-day sums across the top 65, on every day, and
  coverage of at least 90 % of the carry's coins. If the gate fails, phase B is not run and the result is recorded.

**Phase B, forward only, one cluster.** Two 1x sleeves on `hl_shadow.refresh_carry`'s live inputs, both scored by `hl_shadow.carry_score`:

- `carry_sameday`: the signal at day t's close is minus the 7-day sum through day t of the predicted-at-settlement rates.
- the live Monday form, unchanged, as the comparison.

Both use the same Monday rebalance, universe (`carry_universes`), inverse-vol weights, `sleeve_scale`, costs and delisting rule. The first
scored day is the first UTC day after the main agent switches it on, and it is written in the first record.

## Control

The same book with the predicted signal shifted one day: the live lag, on the same source. This isolates the value of the day from any
difference in the source.

## Bar

- Read at 26 weeks; it decides nothing then.
- **Decision at 52 weeks:** the same-day sleeve passes `hl_shadow.verdict_carry` (weekly t >= 2, mean above zero).
- Its Sharpe is above both the live Monday form's and the shifted control's.
- The paired daily difference (same-day less Monday) has a positive mean with a Newey-West t of at least 2 (lag 7, because the positions are
  held a week).

## What a pass would justify

A written proposal to feed `hl_core_targets.json` from the same-day signal, shipped OFF behind a flag first, with the owner's go. Until then
nothing traded changes.

## Weak points

- `predictedFundings` is a prediction. Late in Binance's window it should be close to the settled rate. Phase A measures this rather than
  assuming it.
- If the reply misses a coin, that coin has no signal. Phase A reports coverage.
- 52 weeks is long, and the carry earned almost all of its whole-record Sharpe (0.69) in 2026, so the forward year carries a regime risk.

## One cluster

Phase A is a measurement and adds no trial. Phase B is one cluster: the trial count goes to the count at merge plus one.

## Forward rules (registration, written 2026-11-21 before any data exists; code `apex/fund/paper_ideas.py`, tests `tests/test_paper_ideas.py`)

- **Data.** From 2026-11-21, `apex/venue_recorder.read_hyperliquid` adds `bin_rate`, `bin_next_ms` and `bin_interval_h` to each
  Hyperliquid row, plus the same fields for Bybit. They come from the same `predictedFundings` reply and are null where the reply has
  no entry.
  - This uses one file, not the separate `data/venues/hl_predicted/` file the draft named.
  - **The reply's shape is unverified.** It was taken from the repo's test fixture, not from a live reply. An entry of an unknown shape
    is counted in the run log (`xv.unknown`, with one sample) and is never written as a rate.
  - First check on the PC: the `_runs/` line's `xv.bin` should be about the number of coins Binance lists.
- **Switch.** OFF until `python -m apex.fund.paper_ideas enable carry_sameday` writes `state/fund/paper_ideas/ENABLED_carry_sameday`.
  `carry_sameday_start.json` records the switch time. Nothing before it is counted.
- **Signal.**
  - For each coin and Binance settlement S, take the last prediction read before S, and only if it was read within 2 hours of S.
  - Sum these per UTC day of S. The 00:00 settlement belongs to the day it opens, as in data/universe.
  - A day counts only when every settlement of that day has a prediction: 24 / interval of them. The interval is the reply's, else the
    coin's own spacing, else 8 hours.
  - The signal at day t's close is minus `rolling(7, min_periods=5)` of those sums through day t, with no lag, on hl_shadow's frozen
    lists (`carry_universes`).
- **COLLECTING until 7 recorded days.** A recorded day is one where at least one coin's day is complete. The signal is blank before the
  7th recorded day.
  - The books enter at the first Monday close on or after max(7th recorded day + 1, switch day). The extra day lets the shifted
    control be whole too.
  - The first scored day is the day after that Monday. `read_on` and `decide_on` count from it, and the summary records them.
- **Books.** All are 1x, built with `hl_shadow.carry_weights` (Mondays, top and bottom third of 50, inverse vol, the 5e5 floor) and
  scored with `hl_shadow.carry_score`. Costs are 4.5 bp plus 2 or 6 bp, net of Hyperliquid funding, and the entry is charged on the
  first scored day.
  - `carry_sameday`: the signal above.
  - `carry_sameday_monday`: the live form, read from hl_shadow's caches exactly as `refresh_carry` builds it (tested equal).
  - `carry_sameday_shifted`: the control, the predicted signal one day late.
- **Phase A** runs beside the record from the first recorded day. It compares against Binance's settled rates in `data/funding_raw`,
  which only `python -m apex.cap_switch download` refreshes; the archive publishes a month after the month ends.
  - It is decided on the first 28 days that have a comparison. PASS needs a rank correlation of at least 0.95 between the predicted and
    settled 7-day sums, across that day's list of at least 15 coins, on every one of those days, and coverage of at least 90 %.
  - **Change from the draft.** Phase B is recorded from the start instead of waiting for phase A, so no forward day is lost. If phase A
    FAILS, the verdict is VOID: the record goes on and is never judged.
- **Read** at 26 weeks; it decides nothing.
- **Decide** on the first 364 scored days. CANDIDATE needs all of these:
  - `verdict_carry` gives CANDIDATE (weekly t >= 2, mean above zero);
  - its Sharpe is above both the Monday book's and the shifted control's;
  - the paired daily difference (same-day less Monday) has a Newey-West t, lag 7, of at least 2.

  Otherwise FAILED. Later days decide nothing.
- **One cluster, one trial.** The count goes to the count at merge plus one.
