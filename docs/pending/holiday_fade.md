# Registration: `holiday_fade`, the weekend fade moved to Asian exchange holidays, judged forward (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-20, before any price of a counted closure exists (the first counted closure's last home session is 2027-02-05). Drafted as idea 5 of
docs/pending/autopsy_new.md; the owner said build it. Code: `apex/holiday_fade.py`, tests `tests/test_holiday_fade.py` (synthetic data only).
`hl_xyz.weekend_fade`'s per-weekend arithmetic was factored out into `hl_xyz.fade_event`, which `weekend_fade` now calls; its output is bit-identical to before
(checked on synthetic worlds in every mode: stale signal, double cost, standard fee, sign, holidays skipped, delist exit, random side).

## What it tests

Whether `weekend_fade`'s mechanism (a thin book sets the oracle while the home market is shut, and the price snaps back when it reopens) shows in the longest
closures there are. `night_fade` (68) failed its holdout, and the registry's reason was that weekends have longer closures and thinner books than weeknights. Asian
exchange holidays (Lunar New Year, Chuseok, Golden Week, China's Labour Day and National Day) shut a home market for two to five sessions plus weekends. Section
11 also said no further closed-session fade would run on dates already seen, so this one counts only closures after its registration.

## The rule

- **Markets:** the `NIGHT_LOCAL` single stocks on `xyz`, each with its home exchange as `night_fade` grouped them: KRX (SKHX, SMSN, HYUNDAI), HKEX (MINIMAX,
  ZHIPU, SHEIN), mainland China (GIGADEV, CXMT, UNITREE, CAMBRICON, CATL, AMEC, INNOLIGHT, YMTC), JPX (KIOXIA, SOFTBANK, IBIDEN). India's RELIANCE and JIO are
  left out, as the draft names only Korean, Japanese and Chinese holidays.
- **Closures:** from the table fixed in code (`HOLIDAYS`, below), a run of shut weekdays, weekends inside it bridged, of **two or more sessions**. Its last home
  session is the weekday before it, its reopen the weekday after. **A Monday reopen is left out**: that window is `weekend_fade`'s own for these markets, so no
  position is counted twice (as `night_fade` left Sunday nights to it). Only closures whose last home session is after 2026-11-20 count.
- **The arithmetic** is `weekend_fade`'s (`hl_xyz.fade_event`): against the move from the last home close to four hours before the reopen when it is 1 % or more,
  in four hours before the reopen and out four hours after, one times capital per closure split by inverse 30-day volatility, the entry side at twice the slippage
  (`slip_bp` by volume rank, growth-mode fees), funding charged, the $1M trailing median volume floor and volatility as known on the last home session.
  On the 4-hour bars: the last home close is `night_fade`'s reference, the bar closing at 12:00 UTC on the last session (16:00 UTC for Japan, whose night session ends
  at 15:00); every exchange here reopens between 23:20 and 01:30 UTC (`night_fade`'s table), so to the nearest bar the window is `weekend_fade`'s: **in at 20:00 UTC
  the evening before the reopen day, out at 04:00 UTC on it**.
- **Late:** the move read a bar earlier (to 16:00 UTC), entering at the same time, as `weekend_fade`'s stale version. **Double cost** and the **standard 9 bp fee**
  are reported; double cost gates.
- **Prices:** the venue's own finished 4-hour bars as `hl_xyz.load` reads them, forward from registration. The draft says "on the tape's real prices"; that is read
  here as forward, recorded prices with nothing backfilled from before registration. The tape's book snapshots are not used for the return, and a real-cost reading
  from them (as `hl_xyz.report_costs` does for weekends) is not built.

## The holiday table (fixed 2026-11-20, before any price of these closures was read)

Sources, read 2026-11-20: KRX, the 2027 calendar guidelines (Korea Aerospace Administration) plus KRX's year-end closing on 31 December; JPX, jpx.co.jp
"Market Holidays" for 2026 and 2027 plus JPX's standing closure of 1 to 3 January; HKEX, circular SEHK CT 077 of 2026-06-01 (2027 holiday arrangements);
mainland China, the State Council's 2027 schedule (Guo Ban Fa Ming Dian [2026] No. 10, 2026-11-05), the exchanges trading no weekend make-up day. KRX's closure
on 2027-05-03 (Labor Day's substitute) is not confirmed for the exchange; it is a single Monday, so it changes no closure. Table hash (first 12 hex of
`table_hash()`): `61a313bbd97e`.

Counted closures in the table (exchange, last session, reopen, sessions):

| Exchange | Last home session | Reopen | Sessions |
|---|---|---|---|
| HKEX | 2027-02-05 | 2027-02-10 (Wed) | 2 |
| KRX | 2027-02-05 | 2027-02-10 (Wed) | 2 |
| HKEX | 2027-03-25 | 2027-03-30 (Tue) | 2 |
| China | 2027-04-30 | 2027-05-06 (Thu) | 3 |
| JPX | 2027-04-30 | 2027-05-06 (Thu) | 3 |
| KRX | 2027-09-13 | 2027-09-17 (Fri) | 3 |
| China | 2027-09-30 | 2027-10-08 (Fri) | 5 |
| JPX | 2027-12-30 | 2028-01-04 (Tue) | 2 |

Left out by the Monday rule: China's Spring Festival (reopens 2027-02-15) and the New Year closures of KRX and JPX (reopen 2027-01-04). The table ends 2028-01-04.
**It must be extended for 2028 from the published calendars before 2028 begins**, adding the new table's hash to `TABLE_VERSIONS` with its date in this
registration; a closure added after its last home session has closed does not count. The verdict is refused while the table's hash is not a registered one.

## The control

A random side per leg through the same arithmetic (`fade_event`'s `rng`), **200 draws**, seed 20261124; its mean per reopen day over the draws.

## The bar (112's, on the forward closures)

Closures that share a reopen day (Lunar New Year in Seoul and Hong Kong, Golden Week in China and Japan) are one observation, their mean, so t is not overstated
(tightened). All of: at least **15 counted closures that traded**; mean return per reopen day above zero with t of 1.5 or more; the late version's mean above zero;
the double-cost mean above zero; the random side's mean at or below zero.

## The holdout

There is no development period: every closure is forward. `python -m apex.holiday_fade run` lists the counted closures that traded and their legs, and no return.
`python -m apex.holiday_fade run --open-holdout` gives the verdict **once**, refused until 15 closures exist and the table is a registered one, and records the
opening in `reports/holiday_fade_holdout_opened.txt`. At about eight closures a year on this table, that is around the fourth quarter of 2028.

## Weak points known now

- Few markets, often related, and many may fail the $1M floor; a closure with no leg does not count, so the wait may be longer.
- Two closures a year share a reopen day, so independent observations are fewer than closures.
- The venue's handling of Asian holidays (whether the oracle follows the book for the whole closure) is the deployer's and was not checked against these dates.

## One cluster

One cluster, one trial. Trial count 292 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/universe.json`, `data/hl/xyz/d1/*.parquet`, `data/hl/xyz/h4/*.parquet` and `data/hl/xyz/funding/*.parquet` for the `NIGHT_LOCAL` markets (what
`hl_xyz.load` reads), kept current by the hourly tick's builder-bar refresh that `weekend_fade`'s forward record already uses.
