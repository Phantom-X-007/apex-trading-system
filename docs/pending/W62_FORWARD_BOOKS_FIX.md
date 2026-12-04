# W62 A18: why the forward books stopped recording, and the owner steps

Status: proposal and owner runbook. Pure Lane A PR `t3/forward-books-recording-fix`. Nothing here was run against live state, a runner or a
scheduled task. Every number below was read on 2026-12-04, read-only, from `C:\Users\User\apex-trading-system\state`, `data\` and `logs\`.

## 1. What the "86/86 missing" in PR #532 actually was

`scripts/run_all_desks_dryrun.py` stage 3 reads `<repo>/state` unless `--state-dir` is given. A git worktree or CI checkout has no `state/`
(it is gitignored), so every book fell back to the offline synthetic panel and counted as missing. PR #532 pinned that offline result. It
was never this PC's state.

Against a copy of the real state (same code, `--state-dir <copy>`, as-of 2026-12-02):

| | before this PR | after this PR |
|---|---|---|
| books with a real forward record | 80 / 86 | 81 / 86 (ts_trend found) |
| missing, with a stated reason | 6, no reason | 5, each with a reason |
| stale (> 3 days behind the as-of day) | not reported | 13 at as-of 2026-12-02 (the 14 desk books less fresh_fade, which has no record); 54 at as-of 2026-12-04 |

At today's date most hl_shadow books are stale too (last stored day 2026-11-30, see 2). The dry-run now prints the stale count, names the
missing books and their reasons, and says `[NO FORWARD LEDGERS in state/ ...]` when it has no state to read.

## 2. Root causes, in order of impact

### A. hl_shadow has crashed on every tick since 2026-12-02 (about 40 active books, fixed in part here)
- `logs/fund_tick.log`: `hl_books failed ... hl_shadow.py _run ... fixed_with_margin ... KeyError: 'BTC'` on every hourly tick. The last good
  run is `state/fund/hl_shadow/summary.json` `"ran": "2026-12-01T21:09:50"`. Every hl_shadow daily file stops at 2026-11-30.
- Cause: W53 (#469, merged 2026-12-02) made `_run` call `refresh_pairs(..., require_canonical_spot=True)`, and `CANONICAL_SPOT_ONLY = True`
  in `apex/live/oms_switches.py`. `apex.risk_guardrails.filter_canonical_spot_pairs` refuses any spot token whose venue `isCanonical` is not
  true. On Hyperliquid none of the five core tokens has it: `data/hl/live/pairs/spot_identity.json` lists UBTC, UETH, USOL, HYPE and UZEC
  (and every other pair) as non-canonical. So every pair was refused, `data` was empty, and the first book (`floor_carry`) raised.
- Downstream: `xyz_shadow` builds `full_stack_*`, `weekend_*` and `stack_guard` only on days every part has, so those stop at 2026-11-30
  too. The stack runners hold with `stale data: 82 h old`, and `alloc_shadow` reports `trend`/`ml` targets 77+ h old.
- **Fixed here (Lane A, `apex/fund/hl_shadow.py`):** a refused pair skips only the books built on it. They are named in
  `summary.json["not_scored"]` and nothing is written for them. The books that read no spot pair are scored again: `binance_carry`
  (`carry_daily`), `ts_trend` (`trend_daily` + `trend_targets.json`), `xs_ml_net` (+ `ml_targets.json`), `unlock_hl` and `unlock_30_hl`.
  `hl_core_targets.json` is not touched while HYPE is refused, so it keeps its old `as_of` and the order runners keep holding.
  `apex/hl_status.py` now raises `paper scoring ran without N book(s)`, so a fresh `ran` cannot hide the skipped books.
- **Not changed here (the policy is Lane B and protected):** see owner step 1.

### B. The tape recorder has recorded nothing since 2026-11-29 (the 14 desk books, the tape lab, fresh_flow)
- `logs/hl_recorder.log`: from 2026-11-29 every 5-minute start ends at once with `finished {"rows": 0 ...}` (1,175 of 1,184 starts
  from 2026-11-29 through 2026-12-04). `apex/hl_recorder.py` stops when the disk has less than `MIN_FREE_GB = 20.0` GB free. C: had 17 GB free at the start
  of this session and 8.4 GB later. `data/hl/tape/*` has no day from 2026-11-30 to 2026-12-03, and only 03:00-10:00 UTC on 2026-12-04
  (while disk had been freed).
- Before that, most days also lack 15:00-23:00 UTC (23:00-07:00 local). The desk books' registered clock (docs/HL_EDGE.md section 46)
  decides once a day from the 21:00-23:00 UTC tape hours, before 12:00 UTC. So `apex/desk_books.decide` has returned `no reading for today` /
  `waiting for the 23:00 hour` / `past the hour for today` every day since 2026-11-21, and `state/desk_books/journal.jsonl` ends on
  2026-11-21. I did not trace why the 2026-11-25 and 2026-11-26 evenings, which have some 21:00-23:00 hours, still gave no reading.
- **Not code.** See owner step 2.

### C. Consumer naming and schema gaps (fixed here)
- `ts_trend`: the producer writes `state/fund/hl_shadow/trend_daily.parquet`. The app (`apex/app/portfolio.py`) and `apex/fund/alloc_shadow.py`
  already read it as `ts_trend`, but the scorer only aliased `binance_carry -> carry_daily`. It now uses `HL_SHADOW_FILE_ALIASES`.
- The scorer and dry-run now report, per book, `forward_gap_reason` (missing) or `forward_lag_days` / `forward_record_stale` (present). The
  summary gains `state_ledgers_found`, `missing_forward_record_books`, `forward_gap_reasons`, `stale_forward_record_books/count`,
  `forward_lag_reference_day` and `forward_stale_after_days` (3, as `apex/live/dynamic.STALE_DAYS`). The fail-closed verifier checks that
  every list matches the rows. Staleness is reported only. The stage 3 pass rule is unchanged.

### D. Books that are missing by design (not bugs, left honest)
| book | why it has no forward record |
|---|---|
| `outcome_taker` | Per-position book, blinded by its registered design (HL_EDGE section 70): nothing but counts before the day-28 look on **2026-12-11 03:00 UTC**. `settlements.jsonl` holds payoffs, not daily returns. Deriving daily returns from it would break the blinding. |
| `xs_carry`, `xs_mom` | Pods of the combined $100k paper fund. `state/fund/decisions.jsonl` (542 cycles, through 2026-12-04) records the pods' budgets and one combined book, never a per-pod return. Giving each pod the combined return would be false. See owner step 4. |
| `rotation_calm` | Its record was quarantined as `rotation_calm_daily.parquet.poisoned_2026-11-30` (XMR1 splice), and it FAILED its forward rule. |
| `fresh_fade` | A desk book whose signal starts 2026-12-04 by design. It has no scored day because of B. |

### E. A lookahead trap closed before it could fire (fixed here)
With `rotation_calm_daily.parquet` renamed away, the next successful hl_shadow run would have re-simulated rotation_calm from `START`
(2026-11-05) into a new daily file. Days that had been seen, and a rule changed after seeing them, would then have been scored as forward
record. `hl_shadow.forward_start` now begins a book's file after its newest `*.poisoned_<date>` marker. `FORWARD_RESTART` pins rotation_calm
to 2026-12-02, the first day after the canonical rule merged. The seen-dates comparison stays in
`rotation_calm_restatement_seen_dates_NOT_EVIDENCE.parquet`, which the scorer never reads.

## 3. Owner steps (each needs your approval; none were done)

1. **Decide the spot-token policy for the hedged-carry books (Lane B: `apex/risk_guardrails.py`, protected `apex/live/oms_switches.py`).**
   Today the rule rejects every HL spot pair, so about 35 of the 86 active books (floor_carry, hype_carry, hl_core, core_turbo_20/30, multi_10/20/30, every
   pm_core_*, full_stack_*, weekend_fade/nh, stack_guard, and the stack runners' carry targets) cannot record. Two options:
   - **(a, recommended)** In a `lane-b` PR, accept a non-canonical token only when it is the identity-pinned instrument in
     `data/hl/live/pairs/spot_identity.json` (same `token_index`, `token_id` and `market` as first priced). Keep the `SPOT_MAX_BASIS_ABS = 0.05`
     basis cap and the W53 series-break check. This keeps XMR1 (Wagyu.xyz) out by basis, and it is the same instrument set the books were
     registered on. Pinned today: BTC=UBTC (index 197, market @142), ETH=UETH, SOL=USOL, HYPE=HYPE, ZEC=UZEC.
   - **(b)** Keep the strict rule, and formally retire or re-register every book above (they can never record again).
   - After (a) is merged and pulled, hl_shadow's next run writes the missed days 2026-12-01 onward from the registered rule (`save_daily`
     appends only days newer than the stored ones and never rewrites one). The rule and its instrument set predate those days, so this is
     forward record, not a backfill. If you choose a *different* universe from the registered one, add those books to
     `hl_shadow.FORWARD_RESTART` with the decision day so the earlier days are never written.
2. **Free disk and keep the recorder running overnight (tape recorder, desk books).**
   - Free C: to well over 20 GB. The tape alone is 8.3 GB, about 310 MB a day (book 171 MB, trades 85 MB, bbo 52 MB). See the 2026-12-04
     disk-full note: prune merged clean worktrees and old pytest temp folders. Check with `Get-PSDrive C`.
   - Confirm the recorder resumes: `Get-ScheduledTaskInfo -TaskName "APEX recorder"`, then watch
     `Get-Content C:\Users\User\apex-trading-system\logs\hl_recorder.log -Tail 5` for `rows` > 0.
   - Keep the PC on and awake from 21:00 to 23:59 UTC (05:00-07:59 local) every day, or move the recorder to the server kit (`deploy/`, see
     the hosting-gap note). No code or registered rule changes: the desk books' missed days stay missed (section 46: "a day missed stays as
     it was").
3. **Pull this PR into the main checkout after merge:** `cd C:\Users\User\apex-trading-system; git pull`. The "APEX fund" task starts a fresh
   `scripts\fund_tick.py` each hour at HH:06:30 (`scripts/install_all_tasks.ps1`), so no runner restart is needed. Optional, to see the result
   at once rather than at the next tick (it fetches public HL data and writes `state/fund/hl_shadow`, as the hourly tick does):
   `python -m apex.fund.hl_shadow` prints the summary with `not_scored` and `spot_pairs_refused`.
4. **xs_carry / xs_mom (catalogue decision, Lane A once decided):** either list them in the catalogue as pods of the `fund` book (its combined
   equity is the record), or approve a per-pod attribution recorder. That recorder would need a hook in protected `scripts/fund_tick.py` and
   would be forward-only from its switch-on day.
5. **rotation_calm:** it FAILED its forward rule and its record is quarantined. Decide whether to retire it (`where = "retired"` in the
   catalogue) or let it restart forward-only on 2026-12-02 once step 1 is done.

## 4. When the books get their first honest forward reads (each from its own registered start)

| books | after what | first new forward day | first verdict |
|---|---|---|---|
| binance_carry, ts_trend, xs_ml_net, unlock_hl, unlock_30_hl | this PR merged + `git pull` (step 3) | next hourly fund tick: the days 2026-12-01 onward are appended | unchanged: their registered weeks (binance_carry 52, the core books 12) |
| the ~35 hedged-carry, pm_core, multi and full_stack books | step 1 (a) merged + pulled | next tick, days 2026-12-01 onward | unchanged |
| rotation_calm | step 1 and step 5 | 2026-12-02 onward only | its yield rule, counted from 2026-12-02 |
| 14 desk books (incl. fresh_fade) | step 2 | the first morning (before 12:00 UTC) after a night with the 21:00-23:00 UTC tape; a day is scored the day after a position is held | looks at 28/56/112/182 scored days (section 46). Missed days are not refilled |
| outcome_taker | nothing (by design) | records hourly already | first look 2026-12-11 03:00 UTC |
| xs_carry, xs_mom | step 4 | forward-only from the switch-on day | 28+ days after |

To read the honest state on this PC (read-only, writes only the scorecard):
`python scripts\run_all_desks_dryrun.py --state-dir C:\Users\User\apex-trading-system\state --as-of-ms <now ms> --output <scratch>\scorecard.json`.
Run in a worktree without `--state-dir`, it now prints `[NO FORWARD LEDGERS in state/ ...]` instead of reporting 86 missing books as if that were this PC's
truth.

## 5. Forward-only discipline kept
- No historical result is written as forward. hl_shadow appends only days newer than its stored ones (unchanged), quarantined books restart
  after the quarantine (new), and the seen-dates restatement stays in its `_NOT_EVIDENCE` file.
- The scorer still counts only `REAL_STATE_LEDGER` rows as forward records. The walk-forward and synthetic panels stay labelled
  `BACKTEST_PROXY_NOT_FORWARD` / `OFFLINE_SYNTHETIC_FIXTURE` and stay out of the forward medians.
