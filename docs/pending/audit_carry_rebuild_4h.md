# DRAFT measurement: `carry_rebuild_4h`, the live premium rebuild on each coin's own Binance funding interval

Status: **draft from the audit of 2026-11-21 (idea 2). A measurement with no trial. Not run.**

## Why

- `hl_shadow.rebuild_funding` (hl_shadow.py:70-75) applies Binance's 8-hour formula to every coin: "uses the 8-hour form for every coin,
  since a coin's interval can change."
- Its own docstring gives the cost of that choice. The rebuild tracks real 7-day funding at 0.90-0.99 on 8-hour coins, but only 0.72-0.85
  on 4-hour coins.
- The carry ranks on this rebuild, so the top and bottom thirds are partly decided by formula error on the 4-hour coins. Those are often
  the crowded ones: Binance shortens the interval when a rate sits at its cap (HL_EDGE 111, `cap_switch`).
- cap_study and carry_timing score the live form on **settled** Binance funding, not on the rebuild. Even the "live form" evidence is
  therefore not the live signal (finding S04 in the audit part file).
- Not dead: never measured. `cap_switch` (111) downloads each symbol's interval history (`data/funding_raw`, `fundingInfo`). That is the
  input this measurement needs.

## Mechanism

None new. This is signal fidelity: the same carry, ranked on a rate closer to what Binance actually charged.

## Data (on the PC)

- `data/hl/live/premium/<coin>.parquet`: the hourly premium closes the live signal uses.
- `data/universe/<SYM>.parquet` and `data/funding_raw`: the settled rates.
- `cap_switch download`: the interval history.

## The rule

1. For every day since the premium cache began and every coin in the frozen `carry_universes` lists, compute three daily rates:
   - the current rebuild (the 8-hour form);
   - a rebuild on the coin's interval that day (4-hour: average premium over 4 hours, the same clamp, 6 settlements a day);
   - the settled daily sum.
2. Report, for 8-hour and 4-hour coins apart:
   - the correlation of each 7-day sum with the settled one;
   - the share of days on which a coin's carry side (top third, bottom third, out) differs between the two rebuilds;
   - the weight-weighted share of the book that changes side.
3. Report the same on the frozen live weights (`hl_core_targets.json` history, if kept) as a check on scale.

## Decision

- If the interval-aware rebuild raises the 4-hour coins' 7-day correlation to at least 0.90, and the side differs on more than 5 % of
  weight-days, write a code proposal: `rebuild_funding(premium, interval_h)`, shipped OFF behind a flag.
- Otherwise record the result and change nothing.

No return is computed, so there is no trial.

## Weak points

The interval history is only as good as the download. A coin with no record is treated as 8-hour and named in the report.
