# Registration: `absorb_gate`, absorption as a momentum-crash gate on `ts_trend`'s shorts (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-20, before any run of this rule. Drafted as idea 3 of docs/pending/autopsy_new.md; the owner said build it. Code: `apex/absorb_gate.py`, tests
`tests/test_absorb_gate.py` (synthetic data only).

**For the main agent to decide before registering:** cluster 209's registration (HL_EDGE section 34) says that if `absorb_low` fails, "the opposite is not tried,
and neither is another window, coin list, threshold or asset, **nor the share used to size another book**." `absorb_low` failed. This rule uses the share to gate one
side of another book, which is close to sizing it. The owner's instruction was to build it, and it is built; whether 209's line forbids registering it is not this
builder's to decide. Its window, list and coin floor are 209's own, unchanged; the threshold is new (an 80th percentile, not 209's median).

## What it tests

Whether trend's losses on rebounds are concentrated where the market has become one trade. When absorption (the largest eigenvalue's share of the coins'
correlation matrix) is high after a fall, every short in a trend book is the same short, and a bounce hits all of them together. Unlike 249 (sizing on variance) and
229 (on and off by rule form), this gates one side on correlation.

## The rule

- **The book:** `ts_trend` as `apex.broad.sleeves` builds it on the survivorship-free Binance perp universe (`broad.load_universe`, from 2022-01-01): per coin, the
  sign of the mean of vol-normalised 20, 60 and 120-day returns, among the 50 most liquid, inverse volatility, 1 % risk unit, rebuilt daily. Costs and funding as
  209 charged them (`hl_multi._net`: 5 bp taker plus rank slippage, funding paid on what is held).
- **Absorption:** `hl_absorb.absorption` exactly (the 50 largest on `broad.eligible`'s list with all 30 of the last daily log returns, at least 20 coins; read
  through the same day). **High** when today's share is above the 80th percentile of the 365 days before today, with at least 180 of them (209's history rule).
- **Fell:** the mean 30-day log return of today's 50 largest (the same list) is below zero, through today's close.
- **The gate:** on a close where both hold, every short weight of `ts_trend` is set to zero for the next day. Longs are untouched and nothing is given to them.
- **A day late:** the gated book shifted one day. **Double cost:** `_net`'s costs times 2.

## The control

The gate's spells inside the scored period, each the same length, placed at random inside the same period without overlapping, so the number of gated days is
exactly the gate's (tightened from the draft's "the same number of gated days placed as random spells of the same lengths": `hl_more.random_spells` lets spells
overlap and so can gate fewer days). Through the same book and costs. **100 draws**, seed 20261122.

## The bar, on development (2022-03-01 to 2024-12-31)

All of:
- Sharpe above `ts_trend`'s on the same dates and costs;
- maximum drawdown smaller than `ts_trend`'s, **both** as traded and with the gated book scaled to `ts_trend`'s volatility on the same dates (tightened: removing
  shorts lowers exposure, and less exposure alone should not pass a drawdown test);
- Sharpe a day late above zero, and at double cost above zero;
- Sharpe above the control's 95th percentile.

## The holdout

2025-01-01 to 2026-09-30, opened **once** by `python -m apex.absorb_gate run --open-holdout`, refused unless development passed, recorded in
`reports/absorb_gate_holdout_opened.txt`. It survives on the same checks on the holdout dates (the draft named no holdout bar; the development bar is used, control
included). A survivor is a paper book beside `ts_trend`, nothing more.

## Weak points known now

- The share needs 180 days of its own history, so the gate cannot act before about August 2022; development is about 29 months of possible gating.
- Few independent spells fit in under three years, as 209 found (14 spells there).
- High absorption after a fall may only restate a falling market; the 30-day fall condition is part of the rule, so the control (same spells, random dates) is
  what separates the two.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes up by one when merged.

## Data on the PC

`data/universe/*.parquet` (close, qvol, funding per Binance perp; `broad.load_universe`).
