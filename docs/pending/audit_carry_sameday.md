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
