# xyz opening-range breakout

`apex/xyz_orb.py` is a forward research scorer for xyz equity and index perps.
It does not place orders or create a live trading allocation. The design and
constants below were already present in the interrupted implementation; the
completion work preserves them. The module names 2026-11-12 as its registration
date. That assertion alone is not independent proof of when the design was
registered or whether outcomes had previously been inspected.

## Preserved design

- First eligible forward date: **2026-11-13**. Earlier sessions are diagnostic only.
- Fixed universe: `US_UNIVERSE` in the module (two US indices and named US stocks
  and ADRs). Long and short are separate cells, one first trigger per side/day.
- NYSE session in `America/New_York`, including DST, listed holidays and early
  closes. The hardcoded calendar covers 2026 and 2027 and refuses other years.
- Range: the 09:30, 09:35 and 09:40 five-minute bars. Trigger: first subsequent
  completed bar closing strictly outside the range; entry at that close.
- Latest entry close: 15:30; flatten at 15:55. Early-close equivalents: 12:30
  and 12:55. Stop at range midpoint, target 1R, reject risk below 0.05% of entry.
  Stop wins a same-bar stop/target tie; an open through the stop fills at open.
- Eligibility: currently listed, trailing daily median notional at least $1M,
  range notional at least $20,000, and observed median half-spread no greater
  than assumed slippage. Volume uses the existing `hl_xyz` rolling 30-day model
  with its minimum of ten observations, cut off at session-day 00:00 UTC.
- Cost per side: 0.9 bp taker in growth mode, otherwise 9 bp, plus 1/3/8 bp
  slippage at volume ranks 1–10/11–30/31+. Held hourly funding is included.
- Each cell's daily net bp is the mean of its trades, zero when it has no
  trades. Checkpoints are 28, 56, 112 and 182 scored sessions. Candidate requires
  t >= 3.9 and positive means in both halves; otherwise the final look is FLAT.
  Eight planned reads take the module's recorded count from 1,256 to 1,264.
- With no missed sessions, look dates are 2026-12-23, 2027-02-04, 2027-04-27 and
  2027-08-06. Candidate means eligibility for one registered cluster and a paper
  book, not permission to trade live.

## Commands and files

Run from the repository root:

```powershell
python -m apex.xyz_orb status
python -m apex.xyz_orb forward
python -m apex.xyz_orb forward --day 2026-11-13
python -m apex.xyz_orb verdicts
```

`status` reads local state and reports counts only. `verdicts` reads local state
and evaluates only reached checkpoints. An unresolved earlier session blocks
checkpoint evaluation of later sessions, even when those later sessions have
already been scored. This makes retries independent of journal append order.

`forward` requests public candles/funding as needed and writes research state.
It waits until ten minutes after the session close. It requires the local
`data/hl/xyz/universe.json`, daily volume history and recorded opening-window BBO
tape. It uses local funding first; the CLI fills missing hourly observations
through `hl_xyz._funding`. A Python caller must explicitly pass
`funding_fetch=hl_xyz._funding` for that fallback; its default is local-only.

State is under `state/xyz_orb/`: `bars/YYYY-MM-DD.parquet` caches observations,
`trades/YYYY-MM-DD.parquet` stores scored rows, and `journal.jsonl` records final
day summaries. Already journaled days are returned unchanged. Failed candle
fetches do not freeze a partial universe. Incomplete cached sessions are retried.

`waiting_tape`, `no_bars`, `waiting_exit_bars` and `waiting_funding` are pending,
not zero-return days. A gap after entry prevents an outcome until an exit can be
resolved; missing or nonfinite held funding prevents a net score. A gap before
the trigger remains the specified no-trade rejection. No-tape days become
terminal `unscored_no_tape` after the 16-day candle reach and do not count toward
looks. Other pending data conditions continue waiting; they are not silently
converted to flat days.

Diagnostic commands, never checkpoint evidence:

```powershell
python -m apex.xyz_orb backfill
python -m apex.xyz_orb replay
python -m apex.xyz_orb timemachine xyz:TSLA 2026-11-17
```

`backfill` downloads available candles and writes session caches. `replay` writes
`reality_check.json` for cached pre-forward sessions; missing tape may waive its
spread test, so it is not equivalent to the forward sample. Missing funding
suppresses affected aggregate net results rather than assuming zero funding.
The Time Machine is seeded path resampling (10,000 paths, seed 19, two-bar time
window, at most 59 prior full sessions, minimum 20); it is not a forecast or a
parameter-selection tool. None of these diagnostic commands was run on real
data during completion.

## Integration and remaining limits

Both hourly tick entry points now call the forward scorer after xyz refresh,
with the funding fallback; research status includes `status_line()` when its state
exists. Run only one tick entry point against a given state directory. Backfill
and replay are manual diagnostics. Source wiring alone is not evidence that a
deployed runner executes it. No process was restarted for this work.

The module uses current listing and growth-mode metadata for historical days,
matching `hl_xyz`; it does not reconstruct point-in-time listing/fee history.
Stale metadata or incomplete daily volume history can affect eligibility and
costs. The built-in tape readers expect hourly `bbo` and `trades` CSV gzip files;
any change to that storage layout needs matching reader integration. BBO
coverage is checked across the window, not as continuous per-coin coverage.
Bar-based fills and funding timing use the exit bar's close time and do not
recover within-bar event ordering. The resampling diagnostic uses -1R for a
stop, so simulated gap losses are less conservative than actual-bar scoring.

The forward scorer now holds an OS writer lock, and journal publication uses
atomic replacement. A failed publication preserves the earlier journal; an
incomplete legacy tail is refused and retained for investigation. Competing
writers fail visibly rather than duplicating a scored day. A pending earlier day can indefinitely defer later
checkpoint reads; investigate the missing data without replacing observations
or relaxing research gates.

Offline verification: `python -m pytest -q tests/test_xyz_orb.py` covers the rule,
calendar, costs, funding, retry behavior and chronological checkpoint handling.
