# Registration: `holiday_fade_global`, `holiday_fade` (131) with more exchange-closure calendars, to reach its 15 closures in months and not in 2028 (one trial; the main agent merges it and raises the count)

Written 2026-11-29, **before any price of a counted closure of this trial exists and before any new calendar table is frozen.** Track F sibling of `docs/APEX_MASTER_STRATEGY.md` section 14C row D `holiday_fade` (131)
("**(3)** too slow. Register a sister trial that adds more exchange-closure calendars (HK, Korea, India, Middle East) to reach 15 events in months, not years"). Parent: `docs/pending/holiday_fade.md`,
`apex/holiday_fade.py` (table hash `61a313bbd97e`, eight counted closures a year, "around the fourth quarter of 2028" for 15). **This page does not edit the parent, its table, its bar or its `TABLE_VERSIONS`.**

## What it is

The same mechanism and the same arithmetic as 131 (`hl_xyz.fade_event` on the xyz single stocks whose home market is shut: in at 20:00 UTC the evening before the reopen day, out at 04:00 UTC on it; one times capital
per closure; growth-mode fees; twice-slippage entry; funding charged; $1M floor; the move from the last home close, entered only if 1 % or more). The only thing that grows is **the list of closures**. No parameter of
the fade is touched, so the trial count rises by one, not by one per calendar.

## What is added (and what is deliberately not)

| Stratum | Closures | Counts toward the 15 |
|---|---|---|
| **A: parent's table** | The eight 131 closures (KRX, HKEX, JPX, SSE/SZSE) with **two or more** sessions shut and a **non-Monday reopen** | Yes, identically to 131 |
| **A+: new exchanges** | The same definition (two or more sessions, non-Monday reopen) on **NSE/BSE (India)** and the **Gulf exchanges (Saudi Tadawul, ADX, DFM)**, for the xyz markets whose home exchange is one of them | Yes, pooled with A |
| **B: single-session weekday closures** | Exactly one shut weekday, reopen Tuesday to Friday, on every exchange above (KRX, HKEX, JPX, SSE/SZSE, NSE/BSE, Gulf) | **No.** Reported separately, with its own count and its own bar when it reaches 15; it cannot rescue A, and A cannot be rescued by it |

Why B is separate: 131's mechanism is the *longest* closures ("two to five sessions plus weekends"), and 131's own registry reason for `night_fade` failing was that weekends have longer closures and thinner
books than weeknights. A one-session closure is the weaker version of the mechanism. Pre-registered prediction: **if the mechanism is real, the mean return per closure rises with sessions shut** (B < A at two to three sessions < A at four or more). Reporting B beside A is a dose-response check on the
mechanism, not a way to reach 15. **HK and Korea** (named in 14C) are already in the parent's table, so this page adds no new calendar for them; their 2028 closures enter by the parent's own yearly extension. What this page adds that is new is India, the Gulf, and the separate stratum B for every exchange.

What is **not** added: Monday reopens (`weekend_fade`'s own window, so no position is counted twice); unscheduled closures (typhoon, "black rainstorm", elections called late): the table must be known in advance; any market
whose home exchange cannot be named from the xyz universe at freeze time.

## The calendar table: frozen later, from published sources, by hash

This page **does not contain a calendar.** No date for NSE/BSE or the Gulf exchanges is written here from memory: a closure date typed from memory is exactly the kind of table error that would silently
drop or add events. The table is built by a separate PR that (1) reads each exchange's *published* holiday list for the years it covers, with the source and the day it was read recorded in the code comment, as the parent did;
(2) names the xyz markets for each home exchange by reading `data/hl/xyz/universe.json` on the PC at that time (**if no xyz market has a Gulf or Indian home exchange, that calendar contributes nothing and is dropped,
not padded**; the parent's code comment notes RELIANCE and JIO as India-listed names and says nothing of the Gulf); (3) computes `table_hash()` for the new table and adds it to `holiday_fade_global.TABLE_VERSIONS` with its date;
(4) **before any price of a counted closure is read**, publishes the count it projects. The verdict is refused while the hash is not a registered one, as in the parent. Islamic-calendar closures (Eid) move by about
eleven days a year and are announced late by some exchanges: they enter the table only when the exchange has published them, and a closure added after its last home session has passed does not count.

## The projection rule (the "months, not years" claim has to be shown, not asserted)

Before the first counted closure of the new table, the PR that freezes it prints, per stratum, the number of closures by date and **the date the pooled A count reaches 15** (counting only xyz markets that exist and pass the $1M floor at freeze time).
- If A reaches 15 by **2027-12-31**, the trial runs; it is then roughly a year ahead of the parent.
- If it does not reach 15 within 18 months of the first counted closure, the trial is **not run** and the parent's 2028 wait stands; a page that cannot be faster than the parent adds a trial count and nothing else.
- Stratum A closures that share a reopen day (Lunar New Year in Seoul and Hong Kong, Golden Week in China and Japan; Eid at Riyadh, Abu Dhabi and Dubai) are **one observation**, their mean, exactly as the parent does, so the count cannot be inflated by listing one holiday on several exchanges. This is the main way "15 closures" can fall short of the calendar count, and the projection reports observations, not rows.

## Bar, control, holdout (the parent's, on the pooled A closures)

At least 15 counted closures that traded; mean return per reopen day above zero with t of 1.5 or more; the late version's mean above zero; the double-cost mean above zero; the random side's mean at or below zero (200 draws, **seed
20261129**, new). Every closure is forward: there is no development period and no closure before registration counts. The verdict is read **once** (`run --open-holdout`), refused until 15 observations and a registered table exist,
and recorded in `reports/holiday_fade_global_holdout_opened.txt`. A survivor is a paper book beside `weekend_fade`'s ramp, nothing more.

## Code that must land first (not in this PR)

`apex/holiday_fade_global.py` with its own `HOLIDAYS`, `EXCHANGE_OF`, `TABLE_VERSIONS` and strata, reusing the parent's `closures()` and `hl_xyz.fade_event` unchanged; tests on synthetic worlds (bit-identical output
to the parent on the parent's table; strata separated; same-reopen-day closures merged to one observation; a table with an unregistered hash refuses the verdict; a closure added after its last home session does not count).
That PR is Lane A. Nothing is run under this page until it lands.

## Weak points known now

- The new markets may be few or fail the $1M floor, in which case the projection rule ends the trial before it starts.
- Whether the venue's oracle follows the book through the whole closure is the deployer's and is not checked against these dates (the parent's own caveat).
- Islamic-calendar dates are the least certain part of any table; the "published first" rule is what protects against them.

## One trial

One trial. The trial count goes up by one when merged (`apex/trials.py` is protected and is not edited here).
