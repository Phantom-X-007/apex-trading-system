# Registration: `fade_cross_only`, the weekend fade on the builder markets the mainnet pilot can actually open, judged on forward weekends (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21, before any run of this rule. Drafted as audit idea 5 (docs/pending/audit_fade_cross_only.md). Code: `apex/fade_cross_only.py` on the shared
engine `apex/fade_forward.py`; tests `tests/test_fade_cross_only.py`, `tests/test_fade_forward.py` (synthetic data only). `apex/hl_xyz.fade_event` gained two
optional arguments, `move` and `legs_out`; left out, they change nothing (tested on every weekend of a synthetic record, and `tests/test_hl_xyz.py`,
`tests/test_holiday_fade.py`, `tests/test_xyz_shadow.py` pass unchanged).

## What it tests

Whether `weekend_fade` (cluster 62) earns on the markets the pilot can trade. The pilot opens only cross-margin builder markets under a unified account
(`mainnet.builder_markets`: margin mode "cross", not delisted; `MainnetVenue.openable` also refuses `onlyIsolated`). 98 of 120 `xyz` markets were
isolated-only on 2026-11-08 (HL_EDGE 36), and HL_EDGE 86 names the cross set that day as CL, SILVER, SP500 and XYZ100. That subset has never been scored.

## Mechanism and counterparty

While the underlying market is shut, the builder perp's price is set by its own thin book. Weekend traders push it; at the reopen the oracle snaps to the
outside price, and the fade is paid by whoever traded the weekend move. On index and commodity markets the pressure is probably smaller (deeper books, CME
futures reopen Sunday 18:00 ET, before the fade's exit), which is why the subset needs its own number.

## Why forward only (the dates)

HL_EDGE section 11, after `night_fade` failed: "No further variants of a closed-session fade will be run on these dates, as more of them would only produce a
lucky one." The audit draft's holdout (2026-07-01 to 2026-11-06) is `weekend_fade`'s own opened holdout, and every weekend since has been read by its forward
record. So **no historical weekend is clean for this question**, and the verdict counts only weekends from Sunday **2026-11-29** (`fade_forward.FORWARD_FROM`,
the first whose Saturday reference bar opens after this registration's week). If the main agent merges this after 2026-11-28, move `FORWARD_FROM` to the first
Sunday after the merge before the first run, and write that date here.

## The rule

- **Markets:** the cross set read from `data/hl/xyz/universe.json` (the venue's `meta` per dex): dex `xyz`, not `isDelisted`, `marginMode` not "noCross" or
  "strictIsolated", `onlyIsolated` not true. Frozen at the first run into `reports/fade_cross_only_universe.json` with its hash; a later run uses the frozen
  list, reports today's beside it, and refuses an edited file. Queue the first run before 2026-11-29 so the list is fixed before the first counted weekend.
- **Book (a), the bar's:** `weekend_fade` restricted to those markets, through `hl_xyz.fade_event` exactly as `weekend_fade` calls it: the move from Saturday
  00:00 to Sunday 20:00 UTC, at least 1 %, against it from Sunday 20:00 to Monday 04:00, one times capital per weekend split by inverse 30-day volatility,
  the $1M trailing median volume floor and volatility as known on Friday, fees as recorded (growth or standard), slippage by rank with twice on the way in,
  funding charged, `delist_exit` as the forward records use it. A weekend counts once its four 4-hour stamps are finished bars and the newest bar is at least
  `STOP_CONFIRM_H` (6 h) past the exit, so no stop is left unconfirmed.
- **Book (b), reported:** the pilot's size, `stack_exec.fade_stress_scale` (a 15 % move against every leg costs at most 4 %) then `stack_exec.net_caps` at
  `NET_XYZ_CAP` 0.10 (stack_core's added sleeves are crypto only, so the builder cap acts on the fade alone).
- **One bar late:** the move read to Sunday 16:00 (`stale_info`), same entry. **Double cost:** costs x 2. Standard 9 bp fee everywhere: reported.

## The control

A random side per leg (`fade_event`'s `rng`), **200 draws**, seed 20261125, on the same weekends.

## The bar, on the forward weekends (fixed now)

Opened once by `python -m apex.fade_cross_only run --open-holdout`, refused before **26 counted weekends with at least 15 traded** (at 52 counted weekends it
opens whatever the count, and fails as under-powered if fewer than 15 traded), refused unless the build check passed, refused a second time; the opening is
written to `reports/fade_cross_only_holdout_opened.txt` before the record is read and the result kept in `reports/fade_cross_only_verdict.json`. All of, on book (a):
1. Sharpe (365, each weekend on its exit Monday, other days zero, `weekend_fade`'s scoring) above **0.5** (`hl_xyz.HOLD_SHARPE`);
2. one bar late above zero;
3. double cost above zero;
4. above the random-side control's **95th percentile**;
5. maximum drawdown within **15 %** (`hl_xyz.GUARD_FADE_DD`, cluster 74's fade cut);
6. at least 15 traded weekends.

DSR is reported at `apex/trials.py`'s count read at run time with `hl_edge.FIRM_VAR_SR`. At 26 weekends and over 300 trials the firm's DSR gate (0.90) will
not be met; that is why a pass earns only what is written below.

## What runs before the verdict

`python -m apex.fade_cross_only run`:
- **Build check:** this module's weekend loop must give `weekend_fade`'s own returns on 2025-10-13 to 2026-11-06 with every market in (returns compared to
  1e-12, never Sharpes). If not, the verdict refuses.
- **Restatement on the seen dates, labelled NOT EVIDENCE:** books (a) and (b) on the cross set, 2025-10-13 to 2026-11-06, today's cross list applied to every
  date (each market's past margin mode is not recorded: a look-ahead on the universe). It is printed because the owner's `builder` switch is a risk decision.
  **It may only argue for less risk** (switching the pilot's builder fade off); it can never support keeping or enlarging it, and it is not part of the bar.
  If the main agent judges that even this breaks section 11's commitment, call `run(restate=False)`; nothing else depends on it.
- **Forward counts:** counted and traded weekends since 2026-11-29; no return.

## What a pass would and would not justify

A pass says the pilot's builder fade, as it can actually trade, has a clean forward record; it keeps the fade a candidate on paper and goes to the owner.
A fail is a reason to switch the pilot's builder fade off (`builder: false` in state/mainnet/config.json), which is the owner's act. Nothing here changes a
live file, signal, weight or limit.

## Weak points known now

- Four or so markets; many weekends may not move 1 % on an index, so 15 traded weekends may take more than 26.
- The cross list is frozen; if the venue moves markets in or out of cross margin, the frozen book drifts from what the pilot can open (reported each run).
- Growth-mode history per market is not public (HL_EDGE 11); today's status is applied.
- Survivorship as every builder test: a market delisted before the download has no history (forward data does not have this fault).

## One cluster

One cluster, one trial. Trial count 302 at this writing; it goes up by one when merged.

## Data on the PC

`data/hl/xyz/universe.json`, `data/hl/xyz/{d1,h4,funding}/*.parquet` (what `hl_xyz.load` reads), kept current by the hourly builder-bar refresh.
