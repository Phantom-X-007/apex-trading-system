# Registration: `absorb_gate_fresh`, `absorb_gate` re-registered after the owner lifted cluster 209's lock, on fresh data only (one trial; the main agent merges it and raises the count)

Written 2026-11-29, **before any return of this rule on any date was computed.** Track F #9/#2 sibling of `docs/APEX_MASTER_STRATEGY.md` section 14C row C `absorb_low`/`absorb_gate` (209)
("**(7)** lift the lock by owner directive; register the gate as a new trial with fresh data only") and the owner decision recorded 2026-11-28, item 1 ("the same rule applies to 209: fresh data only").

## Why this page exists

- Cluster 209 (HL_EDGE section 34) registered that if `absorb_low` failed, "the opposite is not tried, and neither is another window, coin list, threshold or asset, **nor the share used to size another book**."
  `absorb_low` failed development (Sharpe 0.81 against a bar of control + 2 sd, 1.12; its holdout stays locked).
- `docs/pending/absorb_gate.md` (written 2026-11-20) built the gate and HL_EDGE (2026-11-21) recorded it as "built but NOT registered, unrun and uncounted; reopening it is the owner's call, as a new registration that says why 209's line no longer applies."
- **Why 209's line no longer applies:** the owner's directive of 2026-11-28 lifts it for `absorb_gate`, and for `absorb_gate` only. It does **not** license other uses of the absorption share (sizing another book, or the plain
  opposite timer "long BTC and ETH when absorption is high"); each of those needs its own page and the same fresh-data rule.

## The rule (nothing is retuned: `docs/pending/absorb_gate.md`, unchanged)

`ts_trend` as `apex.broad.sleeves` builds it on the survivorship-free Binance perp universe; absorption as `hl_absorb.absorption` exactly; **high** = today's share above the 80th percentile of the 365 days before
today (at least 180); **fell** = the mean 30-day log return of today's 50 largest is below zero; on a close where both hold, every short weight is set to zero for the next day; longs untouched. Costs and funding as
`hl_multi._net`. Late version one day later; double cost twice the costs. Control: the gate's spells, same lengths, placed at random without overlap inside the judged window, **100 draws**, seed 20261129 (a new seed;
the earlier draft's 20261122 is not reused). Threshold, windows, list and floors are fixed by that page and by 209. **No parameter is tried, narrowed or widened under this registration.**

## What "fresh data only" means here (stated so it cannot drift)

| Window | Status | Used for |
|---|---|---|
| 2022-03-01 .. 2024-12-31 (209's development) | **Seen**: `absorb_low` was scored on it, and the absorption series over it is 209's own output | **Not judged. Nothing is selected, tuned or passed on it.** It may be read only as the trailing history the 365-day percentile needs |
| **2025-01-01 .. 2026-09-30** (209's holdout) | **Unopened** for absorption: `absorb_low`'s holdout was never opened; `absorb_gate` was never run | **Judged, once** (below) |
| **2026-10-01 .. registration merge** | Recorded after 209's holdout end, never scored for this rule | Folded into the same single read: the window is **2025-01-01 to the last closed day before the read** |
| After the first read | Forward | A **forward paper book** beside `ts_trend` (gated and ungated, same costs), counted from the day it is switched on; extends the read on the same bar, never replaces it |

**Disclosed, not hidden:** `ts_trend` itself (the book being gated) has been scored on 2025-2026 by other studies, so its un-gated holdout path is known. What has never been seen is which of those days
the gate removes, and the gated path. That is the only thing this window can tell us, and it is why the holdout is judged once, not tuned.

## The bar (on the single read)

All of: Sharpe above `ts_trend`'s on the same dates and costs; maximum drawdown smaller than `ts_trend`'s **both** as traded and with the gated book scaled to `ts_trend`'s volatility (less exposure alone must not pass);
Sharpe a day late above zero; Sharpe at double cost above zero; Sharpe above the control's 95th percentile. **Plus a count floor, new here, so a thin window cannot pass by luck: at least 8 distinct gate spells
inside the judged window;** fewer is reported as `TOO FEW SPELLS` and is not a pass (209's development found 14 spells in 34 months, so 2025-26 may not reach 8; if it does not, the answer is "wait for forward", not "relax").
A pass is a forward paper book and nothing more.

## The read, and the code that must land first

`python -m apex.absorb_gate` today runs development first and opens the holdout only after development passes. That path is **not** this registration. **Nothing is run under this page until a separate PR adds
`run --fresh`**: no development scoring at all, the holdout-plus-recorded window read once through `open_once` (marker `reports/absorb_gate_fresh_opened.txt`), the `prefix_sha256` lookahead proof on the gate
(absorption and the fall flag at day t unchanged by any shuffle of days after t), the spell-count floor, and tests on synthetic data. That PR is Lane A (`apex/absorb_gate.py` is not a Lane B file).

## Weak points known now

- 21 months at most; few independent spells; high absorption after a fall may only restate a falling market. The control (same spells, random dates) is what separates the two.
- The absorption percentile needs 180 days of history, so the first gate days in January 2025 read 2024 data as history only.
- If trend's shorts lose on rebounds for reasons unrelated to correlation, the gate removes shorts that would have paid on other days; the double-cost and late versions do not catch that, the control does.

## One trial

One trial. The trial count goes up by one when merged (`apex/trials.py` is protected and is not edited here). Owner decision of 2026-11-28 is the stated reason; this page adds none of its own.
