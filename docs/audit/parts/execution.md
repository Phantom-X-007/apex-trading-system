# Audit part: execution, OMS and risk (section 3) and data integrity (section 4)

Workstream "execution", ID prefix E, branch `audit_exec` (worktree of the PC's HEAD ce2f50a; snapshot of `state/` and `reports/` from
2026-11-21 03:00 UTC; no `data/`, no exchange access). Everything below marked **verified** was run or read at the cited line; **inferred**
is reasoning from code; **computed** is arithmetic on stated inputs.

## 1. Summary for the owner

The order code is careful: no simulated or real path sends an opening order under HALT, a flatten never waits on a targets file, ids are
written before orders go, and the hard caps hold. What is weak is the part that matters on a bad night: **getting out**. On this PC the
kill switch would often not have worked when it was needed. Three of the last four nights the PC could not reach Hyperliquid for 9 to 11 hours
(the testnet runner's own log, Bali 21:00-09:00), and in those hours nothing on the PC can reduce risk; only the exchange stops can, and while
the PC is up those stops follow the price away instead of capping the loss. When the network is up, a FLATTEN or a tripped limit needs about
50 exchange reads in a row before its first close, none of them retried, so one lost answer delays it by five minutes; it then cancels every
protective stop before closing anything, so a dropped connection at that moment leaves the book with neither; and the closes it sends only fill
within 0.5 % of a price that can be a minute old. In a fast fall that means most closes miss and are retried every five minutes. None of this
loses money on a calm day; all of it shows up on the one day that decides whether the fund survives. For a $100k-$205k book: move the loop to
the server before arming (E11), apply the four drafted fixes (E02-E05), add the kill-switch exit band, and decide the carry leverage with the
worst-week numbers in section 5 (synthetic: about 19 % at 5x, 19 % at 3x and 10 % at 1x in a slow bad week that no stop catches). I fixed three
things in code: the stress module's outage accounting (E01, research only), a stricter mainnet signer (E07), and the simulator's
Windows-only false alarm behind the PC's one failing test (E17), which also exposed that the second-machine alarm looks only 6 hours back. The data side has one real
outage: the wallet, vault and gate recorders have written nothing since 2026-11-20 09:25 because the hourly tick reaches them only after its
42-minute deadline; the fix is to run them first (section 7).

## 2. Findings (new, E01-E17)

Severity is for a $100k-$205k mainnet book. "Blocks mainnet" means: do not arm real money at that size until fixed or consciously accepted.

### E01 (high, fixed in e96f5ef): the stress module drops funding and market loss during an exchange outage
- Area: risk measurement, research only. `apex/stress_committee.py:348` (before the fix): a step with the venue down was skipped whole: its
  funding was never charged, its price move waited in `pending` and was booked only at the reopen, so a horizon ending inside an outage showed
  no loss, and the worst point (`low`) never saw the trough inside the outage.
- Evidence: GPT's regression test, moved to `tests/test_audit_stress.py`: 5 failed before (verified), 35 passed with `tests/test_stress_committee.py` after.
- Fix: the book is marked and charged the scenario's funding every step; nothing trades, triggers or liquidates while down; the reopen is a gap
  for the stops. Effort S. Blocks mainnet: no (but the committee's outage rows before this commit understate loss).

### E02 (high, drafted `docs/audit/pending_fixes/E02.md`): a FLATTEN needs ~50 un-retried reads before its first close
- Area: OMS kill path. `apex/live/mainnet.py:392` (`info`: no retry), `:1382` (any failed account read in readiness returns "held" before the
  pass), plus `stack_exec.run`/`hx.watch` reading the account eight times per pass.
- Scenario: FLATTEN set from the phone during a sell-off; Hyperliquid answers 1 of 50 reads late; the pass returns "held"; next try in 5 min.
  At a 5 % reads-failure rate a flatten pass fails about 92 % of the time (1 - 0.95^50, computed).
- Evidence: `tests/test_audit_exec.py::test_e02_one_timed_out_read_does_not_skip_a_flatten` (xfail strict; with --runxfail:
  `{'status': 'held', 'reason': 'the mainnet account could not be read...'}`); `test_e02_measured_reads_before_the_first_close_of_a_flatten`:
  50 reads, 532 weight (8 account reads of 5 requests, 4 open-order reads, 2 fill reads, 2 meta, 2 allMids). Extends OMS M3.
- Fix: retry idempotent info reads (1 s, 3 s) and meter them as "trade"; optionally cache account_read for 5 s inside a pass (50 -> ~15 reads).
  Checked: mainnet tests 172 passed and DST mainnet seeds 1-23 passed with the diff. Effort S (M with the cache). Blocks mainnet: yes.

### E03 (high, drafted `pending_fixes/E03.md`): a flatten cancels every exchange stop before it closes anything
- Area: kill path. `apex/live/mainnet.py:1426-1427` (`_exch_stops(..., flatten=True)` -> `exch_stops.cancel_all`).
- Scenario: FLATTEN (or a trip already standing) on a 50-leg book: 50 cancel round trips, then the closes; the connection drops after the
  cancels (the PC's commonest fault, E11). The book is left open with no stop on the exchange and no loop able to act.
- Evidence: `test_e03_a_flatten_that_cannot_close_still_leaves_every_position_its_stop` (xfail strict): `held ['BTC','ETH','SOL'] with stops
  only on []; events [... 'cancel','cancel','cancel']`. The pre-cancel is unnecessary: a new trip inside the pass already flattens with stops
  resting (`stack_exec.flatten_now`), the testnet closes with its stops resting every day, and the end-of-pass sync cancels the stops of closed
  positions. Fix: drop the pre-cancel (3 existing tests assert the old order and change with it; 147 passed, DST seeds passed). Effort S. Blocks mainnet: yes.

### E04 (medium, drafted `pending_fixes/E04.md`): an automatic disarm cancels the stops of positions it leaves open
- Area: kill path / human error. `apex/live/mainnet.py:1372-1377`.
- Scenario: the owner sets every share to 0 in the app to wind down (the "approved" item turns hard red), or edits a limit, or moves run.ps1:
  the loop cancels its stops, disarms, and tells him "Nothing manages the real account now". The positions are open and unprotected.
- Evidence: `test_e04_an_automatic_disarm_with_positions_open_keeps_their_stops` (xfail strict): `positions ['BTC','ETH','SOL'] left open,
  stops resting: []`. Fix: keep reduce-only stops when positions are open (drafted); better, flatten or hold instead of disarming on items the
  owner can fix (owner's decision). Effort S. Blocks mainnet: yes (cheap, and it is the exact path a tired owner would take).

### E05 (high, drafted `pending_fixes/E05.md`, OFF behind `exch_stop_trail`): exchange stops chase the price (risk committee 1.1, verified)
- `apex/live/exch_stops.py:213-217` (`fresh` uses `abs`): a stop is re-set whenever the mid moves 25 % of its distance either way. The live
  config already has `exch_stops: true, exch_stop_by_weight: true` (`state/mainnet/config.json`), so the "0.5 % of the account a position"
  promise is what the owner believes; it holds only for a move that covers 10 % inside one 5-minute pass.
- Evidence: `test_e05_a_stop_is_never_moved_further_away_as_the_price_falls`: a long's stop goes 90.0 -> 79.2 on a 12 % grind. In the
  worst-week runs (section 5), 0 of 70 runs fired an exchange stop. Fix: a trailing rule behind a switch; the draft's own test passes with it
  (154 related tests pass). Effort S. Blocks mainnet: yes for the by-weight promise; no if the stops are understood as a 20 % disaster backstop.

### E06 (medium, open, owner decision D3): at carry 5x the gate blocks the largest carry leg whole (causality D3, verified on the snapshot)
- `apex/live/order_gate.py:49` (`MAX_ORDER_EQUITY = 0.40`), applied to the whole parent order. Snapshot `hl_core_targets.json` (as_of
  2026-11-20): PAXG -0.04014 -> -0.4014 of equity at 5x, BTC -0.244, WLFI -0.221 (stress_committee.build_book on the snapshot).
- Scenario: after any flatten or a cold start the testnet book re-enters without its biggest, lowest-vol short; the book is net longer than
  scored. Evidence: `test_e06_the_largest_carry_leg_at_5x_opens_from_flat` (xfail): `size: $80,280.00 is 40.1% of equity, over the 40% an order`.
- Fix: owner decision: cap the multiplier so no leg passes 0.40, or let the gate judge each slice. Mainnet's 5 % clip prevents it there. Effort S. Blocks mainnet: no.

### E07 (low, fixed in f1aa823): the mainnet signer let through orders that are not this machine's (OMS L4)
- `apex/live/mainnet.py:1006` `own_order_refusal` (new): a plain order must carry `ORDER_PREFIX + this machine's tag`; an action with a builder
  fee (ccxt adds one once `approvedBuilderFee` is set) or a `vaultAddress` is refused. Every mainnet send path already carries the id: DST
  mainnet seeds 1-15 sent 48-55 orders a seed, none refused. OMS L4's xfail test un-marked and extended; two signer tests now use a real id.
  Strictly stricter, no switch. Effort S.

### E08 (medium, open; not my file): the daily online ledger check alone can exceed the IP's 1,200 weight a minute
- `apex/fund/ledger_verify.py:546` reads `fundingHistory` and `candleSnapshot` (weight 20 plus 1 per 20 rows) every 0.7 s, through neither
  `apex.ratelimit` nor `hl_data.post`; `scripts/keepalive.ps1:215-223` launches it daily after 01:00 UTC for "about 15 minutes".
- Computed: ~50 requests a minute x 20-45 weight = 1,000-2,250 weight a minute, overlapping the testnet's :20 pass and (armed) mainnet's
  01:25 full pass, whose reads are unmetered and (without E02) fail on the first 429. Other unmetered HL readers: `vault_book`, `hl_outcomes`,
  `crypto_book`, `venue_recorder`, `perp_book`, `fast_watch`, `hl_core_exec.mainnet_mids` (grep, `ratelimit.py:9-11` says so).
- Fix: route `ledger_verify.info` through `apex.ratelimit.acquire(..., "research")` (or `hl_data.post`); same for the others. Effort S. Blocks mainnet: yes (with E02).

### E09 (medium, open): a withdrawal reads as a drawdown and flattens the book
- `apex/live/mainnet.py` `limit_equity` (docstring) + `hl_core_exec._account_halt`: the real account's peak is kept; moving $1,000 out of a
  $5,000 account is a 20 % "drawdown", and even $150 out (3 %) trips the day stop: the loop flattens (paying the spread on every leg) and holds
  flat until risk.json is reset by hand.
  The readiness line warns in words only. Fix: record withdrawals/deposits (`userNonFundingLedgerUpdates`) and adjust the peak and day start,
  or refuse to trade a pass whose equity jump matches a ledger transfer. Effort M. Blocks mainnet: no (a procedure: never withdraw while armed).

### E10 (medium, inferred, open): two armed machines in the same minute double the book, then HALT freezes it doubled
- Server move scenario: the PC is left armed by mistake while the server is armed (arming needs a flat account, which both see). Both full
  passes run at :25 (`LOOP_MINUTE`), both plan from the same flat positions, both send the whole book: 2x gross. The foreign-fill check HALTs
  both 5 minutes later, and under HALT the full pass is limits only (`one_pass`: `lo = ... or halted`), so nothing brings the book back to
  target; the 10 %/3 % stops still run. Not reproduced (needs two concurrent loops on one fake account). Fix: on a foreign-fill HALT, run a
  reductions-only pass towards target (`only_reduce`), and stagger the full-pass minute by host tag. Effort M. Blocks mainnet: no (procedure + checklist).

### E11 (critical, open; operations): the PC loses Hyperliquid for 9-11 hours on most nights
- Evidence (verified, `state/testnet/loop.log`): runs of passes that could not reach the venue: 2026-11-17 15:20 -> 11-18 00:07 (8.8 h, 10
  passes), 11-18 13:20 -> 11-19 00:20 (11.0 h), 11-19 13:21 -> 11-20 00:21 (11.0 h), 11-20 23:21 -> 11-21 00:40 (1.3 h); 70 of 343 passes in all
  ("could not read the account's margin mode (ConnectionError)", "RequestTimeout"). The PC was on: `fast_watch.log` logged every 5 minutes
  ("error"), and the mainnet tape (`reports/data_contracts_2026-11-21.md`) has holes at the same hours. Bali time 21:00-09:00.
- Effect: for those hours no limit, flatten, funding stop or fade exit can act; only exchange stops (E05: wide and walking) protect the book;
  the phone alert path needs the same internet (the ntfy dead-man does fire, off-machine, if set). Fix: run the mainnet loop on the server near
  Hyperliquid before arming (deploy/), keep the PC as viewer. Effort L. Blocks mainnet: **yes**.

### E12 (medium, open): the testnet rehearses a wider exit than mainnet will use
- `apex/live/stack_testnet.py:83-84,136`: testnet closes may pay up to 2 % (CLOSE_SLIP_MAX), escalating to 3-5 % (EXIT_ESCALATE is on);
  mainnet's closes are IOC at 0.5 % (`apex/desk/execution.py:64`, used by `MainnetVenue.submit`). The testnet's "closes fill" record is not
  evidence that mainnet's kill switch fills. Fix: the risk committee's exit band for the kill switch only (guardrail 5): a flatten whose closes
  fill under half within 15 minutes widens to 2 % then 5 %, logged. Effort M. Blocks mainnet: yes (with M1).

### E13 (high for research, open; data): the wallet, vault and gate recorders are starved since 2026-11-20 09:25
- See section 7. `scripts/fund_tick.py:583` runs `fwd_desk` (which records wallets, twaps, twap_lifecycle, gates, vaults first) last of ~45
  steps; `DEADLINE_S = 42*60` (`:28`); `state/fund/health.json` `failed_steps.fwd_desk = {at 02:48:31, TimedOut, count 5}`: the tick started
  02:06:30 and reached fwd_desk one second past its deadline. Newest rows (PC's data_contracts run): wallet_book 2026-11-20 09:22, vault_book
  09:25, gate_recorder 09:25. These hours cannot be recorded later. Blocks mainnet: no.

### E14 (medium, open; data): tape holes during network outages are not recorded as disconnects
- `reports/data_contracts_2026-11-21.md`: every hl_tape hole, including the three nightly 9.9-11.9 h ones, is "UNEXPLAINED (no disconnect
  recorded)", although `apex/hl_recorder.py:311` writes a disconnect on every reconnect. Either the recorder was not running (killed, not
  restarted) or its connect hung without a timeout. Research then cannot tell a dead feed from a quiet one. PC check in section 8.

### E15 (medium, open; data/research): fullrate's receipt stamps run 9-27 s behind the exchange's
- Same report: median receipt minus exchange time 9.2 s (bbo) and 27.2 s (trades) while the PC clock is 0.18 s off Hyperliquid's
  (`state/fund/health.json` clock). That is the process reading late (a backlog), not skew; a cross-venue lead/lag study on these stamps
  measures the PC. Fix: stamp at socket read in a separate thread, or record per-venue lag and exclude rows over 1 s. Blocks mainnet: no.

### E16 (low, open): the 5-minute safety watch is skipped about a third of each hour by the hourly tick's lock
- `state/testnet/fast_watch.log`: 77 and 79 looks a day skipped "the hourly pass holds the lock" on 11-19/11-20 (about 30 min an hour), on top of
  the minutes :05-:09 it skips by design; it follows from the tick's length (E13). Testnet and paper only; mainnet has its own lock.

### E17 (high, open; from the PC's DST failure): the second-machine alarm only looks 6 hours back, and silently skips a failed read
- The PC's full run (Windows, ce2f50a): 1 failed, 3,782 passed; the failure was `tests/sim/test_dst.py::test_sweep[3]`, "foreign_undetected at
  2026-11-25 09:19:23.66: 5 fill(s) under ids this machine never sent (first SOL 0xa8c96f0522b1) and no HALT".
- **Reproduced here exactly** (same time, same text) by making `/proc` unreadable, as on Windows. Root cause, two layers:
  1. *Harness (fixed in 8abb918)*: `apex/sim/world.py` `World.fsync` named the file through `os.readlink("/proc/self/fd/N")`, Linux only. On
     Windows no fsync was remembered, so the simulated power cut at 2026-11-25 08:54:11 cut fsynced lines too: `sent_cloids.jsonl` 3,352 -> 2,081
     bytes, removing the records of seven orders already sent and filled (01:29 and 02:24). `0xa8c96f05`+`22b1` is ORDER_PREFIX plus THIS machine's
     tag (apex-sim-a): they were its own orders, so the loop was right not to HALT, and the harness was wrong to call them foreign. Fix: find the
     file by (st_dev, st_ino) where /proc is missing; new test `test_a_fsync_is_remembered_where_there_is_no_proc_folder` (fails before, passes
     after); seeds 3, 39 and 59 pass under the no-/proc condition (only the known DST-5 kind remains).
  2. *Real gap the trace exposed*: the loop did not judge those fills because `_foreign_fills` (`apex/live/mainnet.py`, cutoff
     `max(now - FILLS_LOOKBACK_H, armed, SENT start)`) reads only the last 6 h back from NOW, and the four passes after the power cut had failed on
     the network, so by 09:19 the fills were 6.9-7.8 h old. Had they been a second machine's, they would never have been judged. On this PC's
     nights (E11: 9-11 h with no reads) every second-machine fill in the first 3-5 hours of an outage escapes the alarm. And a pass whose fill read
     fails just returns `[]` (`except Exception: ... return []`) and goes on to a full pass, opening risk without the check (told only after
     2 such passes). Related (venue workstream's V03): a fill with no client id is treated as the owner's by hand and never judged, so an
     attacker with the agent key, or any system that omits `c`, is invisible to it.
- Evidence: `tests/test_audit_exec.py::test_e17_a_second_machines_fill_inside_a_long_outage_is_still_judged` (xfail strict: clean read at 01:00,
  a machine-b fill at 01:10, next successful read at 08:00 returns `[]`, no HALT).
- Fix (live, for the owner's go): keep `last_ok_ms` in `foreign_check.json` on every successful read and read from
  `max(min(now - 6 h, last_ok_ms - 60 s), armed, SENT start)`, paging userFillsByTime past 2,000 (reconcile.fills_since already pages); a pass
  whose fill read failed runs limits only (no openings) until the check has run; a cloid-less fill is alerted at once and HALTs unless the
  config says the owner trades this account by hand. Effort S-M. Blocks mainnet: yes (it is the only guard against a second machine or a stolen agent key).

## 3. Prior findings, verified and re-ranked at HEAD

"Holds" = still true at ce2f50a (+ my commits). Tests: `tests/test_oms_review.py` 10 xfail tests still fail on their own assertion
(`--runxfail`: 10 failed, L4 now fixed); DST code paths re-read at the cited lines.

| ID | Holds? | Evidence at HEAD | Severity at $100-205k | Fix / status |
|---|---|---|---|---|
| OMS M1 stale mid | yes | `execution.py:806-820` re-reads only between slices; testnet timing in loop.log: `first_order_s` 112.5 s, `per_order_s` up to 5.86 s; a 50-leg flatten prices its last close ~1 min after the watch's read | **high** (raised): on the kill path, with the 0.5 % band, a fast fall makes most closes miss | drafted in OMS review (max_mid_age_s); apply with E12's exit band |
| M2 margin before order | yes | `mainnet.py:1234` | low for the pilot (maintenance 0.12 of equity, initial ~0.24, at 1.68 gross); medium at testnet gross 4.2 | `docs/pending/oms_fixes.md` |
| M3 no retry on reads | yes, wider | see E02 (50 reads, not one) | **high** | E02 |
| M4 no per-minute cap | yes | gate counts cycle/day only | low-medium | as OMS review (shadow first) |
| M5 turnover hold blocks exits | yes | `hl_core_exec.py:401` | low on mainnet (4 = 2x2 cannot bind), medium on testnet (6 = 6) | as OMS review |
| M6 owned.json unbounded | yes, measured | snapshot `stack_core/testnet/owned.json`: 190,875 bytes, 5,118 fill ids, 1,475 cloids, rewritten durably before every order | medium (testnet latency, feeds M1 there); none on mainnet | `oms_fixes.md` |
| M7 <$10 after rounding = failure | yes | `mainnet.py:1239` | low (dust only above $5k) | `oms_fixes.md` |
| L1 HYPE price gate | yes | `hl_core_exec.py:345,474` | low: mainnet's allMids always carries HYPE; real only if HYPE is missing from an answer | as OMS review |
| L2 testnet HALT once a pass | yes | `stack_testnet.py:1851` | low | `oms_fixes.md` |
| L3 foreign-fill cutoff on PC clock | yes | measured skew 0.18 s (`health.json`) | low | as OMS review |
| L4 signer passes any plain order | **fixed** | E07, f1aa823 | - | done |
| L5 ROUND after the gate | yes | ccxt 4.5.45 | low | gate judges rounded size |
| L6 singleton probe window | yes | - | low | - |
| L7 trip only in .bak | yes | xfail test fails | low | as OMS review |
| L8 re-entry after a stop fires | yes, by design | exch_stops now on in config | medium once by-weight stops are tightened (E05): 10 % stops re-enter after every 10 % move | cooldown per coin after a stop fill |
| L9 address request limit | not verifiable here | docs only | medium in a flatten after many unfilled IOCs | measure on testnet |
| L10 HL dedupe of cloids undocumented | yes | idempotency rests on planning from positions (verified in plan(), `execution.py:691`) | low | testnet experiment (DST-4) |
| DST-1 save_owned refuses own late fills | yes | `stack_testnet.py:1601-1605,1514-1519`; live config has RESTING_CLOSES on, so the 2 s re-read runs only when closes rest | medium (liveness: turns mainnet's soft "testnet" item red, pilot limits-only) | as DST doc |
| DST-2 reconcile reads from now | yes | `reconcile.py:462` | low (report only, alert fatigue) | read from 0 / oldest record |
| DST-3 ledger skips older late fill | yes | `reconcile.py:267-273` | low-medium (persistent false ALERT on mainnet) | key by tid |
| DST-4 same-hour ids resent | yes | `hl_core_exec.py:341` | low on mainnet (one full pass an hour, rerun only if one_pass raises); medium on testnet | sequence suffix |
| DST-5 torn journal line | yes | `hl_core_exec.py:454-455` plain append; `mainnet.py:545` strict json.loads -> "testnet journal unreadable" for up to 200 passes | medium (holds the pilot limits-only for days after one power cut) | `inflight.append_lines` + tolerant reader |
| DST-6 batch expiry on PC clock | yes | `execution.py:361` | low: BATCH is off (no `state/testnet/BATCH`) | exchange-clock offset |
| RC 1.1 stops chase | yes | E05 | high | E05 |
| RC 1.2 gap past stop limit fills nothing | code yes (`TRIGGER_SLIPPAGE = "0.1"`, `exch_stops.py:59`); venue behaviour unverified | stress model | medium | testnet rehearsal with a gap |
| RC 1.3 kill switch inside 0.5 % | yes; worse than stated (M1 stale mid, E12 testnet uses 2-5 %) | - | **high** | exit band (E12) |
| RC 1.4 carry net not capped | yes, measured | snapshot book: net -0.56 at 5x, -0.38 at 3x, -0.19 at 1x (net short) | medium | guardrail 2 |
| RC 1.5 margin fit off without hedge | yes | `stack_exec.py:821` docstring ("nothing is cut") | low for pilot, medium for testnet 5x | - |
| RC 1.6 cold start held by turnover | not today | snapshot book at 5x: gross 4.22 < 6, `cold_start_held: None` | low | - |
| RC 1.7 fade = net cap | yes | `net_caps` | low | - |
| RC funding stop loose at 5x | yes, quantified | section 5: 0.05 %/h on every leg for a week: -19.3 % at 5x with no stop firing (only the throttle) | **high** for 5x, medium at 3x | guardrail 3 (stop / multiplier, or a book-level drain stop) |
| RC day stop "checks hourly" | **partly wrong** | mainnet checks every 5-min pass (`one_pass` -> `hx.watch`), the testnet's fast_watch every 5 min (when not locked out, E16); overshoot is a 5-minute move plus the 20 s confirm | - | correct the doc |
| Causality D1 carry 2-3.3x evidence | yes | `MAINNET_CORE_CARRY_MULT = 3.0`, `CORE_CARRY_MULT = 5.0` (`stack_exec.py:1423`), `stack_targets` doubles | high (sizing decision) | owner D1 |
| D2 owner's mix overstated | yes | net caps (code) | medium | owner D2 |
| D3 gate blocks 5x legs | yes, live | E06 (PAXG 0.4014 in today's file) | medium | owner D3 |
| D4 carry fill 0-40 h late | yes | `RUN_EVERY_H = 20` | medium | owner D4 |
| D5 throttle on intraday peaks | yes | `check_halt` updates peak every watch | medium | owner D5 |
| D6 testnet throttle on paper journal | yes | `dynamic.carry_scale` `_same_book` (`dynamic.py:613-619`) | medium | owner D6 |
| D7 band drift threshold | yes | `SLEEVE_DRIFT = 0.01` | low | owner D7 |
| D8 testnet turnover = gross | yes | `LIMITS_MAX` (`stack_exec.py:42`) | medium (testnet only) | owner D8 |
| D9 gear x 5x | moot now | `state/testnet/gear.txt` = 1 (glided down 2026-11-17) | low | - |

## 4. Kill paths: does each reduce risk when it is needed, and how fast

Mainnet pilot as coded at HEAD (`mainnet.main` loop wakes every 5 min on the clock; full pass hourly at :25).

| Path | Checked where / how often | Time to first risk-reducing order (network up) | Fills in a fast fall? | PC off | Internet off (E11) | Venue down | From the phone |
|---|---|---|---|---|---|---|---|
| HALT | `MainnetVenue.submit` and `openable()` per order | immediate for openings; reduces nothing | n/a | n/a | file set via app needs the PC | n/a | app control `mainnet.halt` (needs PC reachable) |
| FLATTEN | next 5-min pass (`one_pass`) | 0-5 min wait + ~50 reads (~15-50 s) + one cancel per held coin (E03) | IOC 0.5 % of a mid up to ~1 min old (M1): many misses; retried every 5 min | nothing | nothing; held | nothing | app `mainnet.flatten` with confirm (H4), via the PC |
| 10 % drawdown / 3 % day | every 5-min pass, on the capped book and the real account, confirmed on a 20 s re-read | as FLATTEN + 20 s, but stops stay on (new trip) | same | nothing | nothing | nothing | told after the fact |
| Funding stop | every pass, 0.1 %/h for 2 hourly prints | next pass | IOC | nothing | nothing | nothing | - |
| Exchange stops | resting on Hyperliquid, mark price | instant at trigger | market within 10 % of trigger; past that nothing (RC 1.2) | **yes** (stays where last set) | **yes** | no (fires at reopen if inside 10 %) | - |
| PC reboot | keepalive never starts the mainnet loop (`keepalive.ps1:6,175`); quiet_alert tells the owner after 12 min | until the owner restarts it | - | - | - | - | alert |
| Automatic disarm (readiness red) | every pass | cancels stops, leaves positions (E04) | - | - | - | - | alert |
| Margin / liquidation | `MARGIN_MAX 0.80` before openings (M2); liq watch alert-only at 20 % | none (alert) | - | venue liquidates | venue | venue | alert |
| ADL | alert-only, formula unverified (`adl.py`) | none | - | - | - | - | - |

Liquidation distance on today's book (computed, snapshot targets): pilot limits: every crypto leg would have to move together ~18x to reach
maintenance; testnet 5x: 127 % market move, 230 % alt-only move. Liquidation is not the near risk; the stops and the kill path are.

## 5. Worst realistic week at carry 5x, 3x and 1x (synthetic prices, real book)

`python docs/audit/parts/worst_week.py` (committed, read-only): the snapshot's real `hl_core_targets.json` and stack_core's last bayes_band legs,
built through `stress_committee.build_book` (live net caps, stack_targets, risk.review), throttle reset to 1, equity $205k for slippage, run hour
by hour for 168 h through `simulate_shock` (with E01) and the runner's own stops. Prices and funding are **synthetic** (no `data/` here); depth is the
module's default model (no tape). Loss is share of equity at the week's end; worst is the trough.

| Book (limits) | Carry | Gross / net | funding 0.05 %/h | funding 0.02 %/h | composite bad week | short squeeze | broad rally | crash (net-short book gains) | crash + outage + PC off |
|---|---|---|---|---|---|---|---|---|---|
| testnet (6x, 25 %/8 %) | 5x | 4.22 / -0.56 | **19.3 %** (no stop; throttle 0.23) | 11.0 % | 12.4 % (8 % day stop) | 12.9 % (day stop 8.5 %) | 13.0 % | -14.2 % | -14.2 % |
| testnet | 3x | 2.55 / -0.38 | 14.6 % | 7.3 % | **18.8 %** (no stop fires) | 10.1 % | 9.7 % | -9.7 % | -9.7 % |
| testnet | 1x | 0.88 / -0.19 | 6.5 % | 2.8 % | **10.1 %** | 6.6 % (trough 11.1 %) | 5.7 % | -5.2 % | -5.2 % |
| pilot (2x, 5 %, 10 %/3 %) | 3x | 1.58 / -0.05 | **10.2 %** (10 % stop) | 4.8 % | 4.3 % (3 % day stop) | 4.1 % | 1.0 % | -0.9 % | -0.9 % |
| pilot | 1x | 0.84 / -0.16 | 6.2 % | 2.7 % | **9.2 %** | 3.6 % | 4.7 % | -4.1 % | -4.1 % |

Composite week: everything +10 % over the week, carry shorts +20 % and longs +10 % more over days 2-4, funding 0.015 %/h against every leg.
Read it as: **the worst week is a slow grind that never trips a day stop**; 3x then loses more than 5x, whose faster loss trips the 8 % day stop
and flattens. In dollars at $205k: 5x ~$40k, 3x ~$38k, 1x ~$21k (testnet limits); pilot limits 3x ~$21k, 1x ~$19k. No exchange stop fired in
any of the 70 runs (E05). Today's book is net short, so crashes gain and rallies lose; the sign flips with the book, which is why the PC run of
`python -m apex.stress_committee run` on real history must replace these numbers.

## 6. Rate limits and clocks

- One mainnet 5-minute pass: ~50 reads, 532 weight before a flatten's first close (measured, E02); every limits pass is similar (~500-600). Average ~120 a
  minute, in bursts of ~600 inside 20-50 s. Unmetered (`ratelimit.py:9-11`), un-retried (E02). The daily ledger check alone ~1,000-2,250 a
  minute for ~15 min after 01:00 UTC (E08). Research callers keep `RESERVE = 300` for trade but only callers that use the bucket.
- Clock domains: PC vs Hyperliquid skew 0.18 s (`health.json`, w32tm hourly): the PC-clock items (foreign-fill cutoff L3, batch expiry DST-6,
  UTC day boundaries) are harmless at that skew. Receipt clocks in fullrate are 9-27 s late (E15): that is processing, not clock.

## 7. Data integrity

Against `docs/DATA_CONTRACTS.md`, using the PC's runs (`docs/audit/codex/data_check.txt`, UTF-16; and `reports/data_contracts_2026-11-21.md`):

| Contract | State (PC, 2026-11-21) | Why / what research must do |
|---|---|---|
| hl_tape trades/bbo/book/ctx | 74-123 holes, the largest 9.9-11.9 h on the nights of 11-17, 11-18, 11-19; 92k disordered and 1.36M duplicate trade rows | holes = the network outages (E11), but none explained by a disconnect record (E14); disorder and duplicates are reconnect replays, and the readers drop them (`hl_recorder.read_tape`, `tape_lab:95`, `flow_mm:275`, `maker_exec:232`: verified) |
| fullrate bbo/trades | 288 holes (23.3 h), receipt lag 9.2 s / 27.2 s | E15 |
| venue_funding | one file, 2026-11-20 14:43-18:44 | runs near the end of the same tick (`fund_tick` after latency); starved like fwd_desk on long hours |
| wallet_book / vault_book / gate_recorder | **stale since 2026-11-20 09:22-09:25**; 64/66/104 holes | E13, below |
| outcome_books / trades | 43 holes; 7.66M duplicate and 268k disordered trade rows | feed replays; `outcome_taker.load_trades` dedupes by tid (verified) |
| micro_book / micro_trades | NO DATA | recorder not running on the PC |
| bars_universe, _ohlcv, metrics_1h, bvol, spot | holes are archive months/days; fixed end dates (2026-09/10) | by design (contracts "open" list) |
| hl_d1, hourly btc/eth, tradfi, funding_recent, notices, depth, shocks | OK | - |

**Why the recorders are stale, and the fix.** `fwd_desk.tick` (`apex/fwd_desk.py:146`) starts with `record()`: this hour's wallet positions,
TWAPs, TWAP lifecycle, gates and vaults ("the part that cannot be made up later"). The tick (`scripts/fund_tick.py`) runs it LAST (`:583`), after
~45 steps including the paper stack runners in-process (`:396-466`), each of which reads mids, funding and settlements, with up to ~2 min per
slow read (`hl_core_exec.mainnet_mids`: 5+15+40 s waits plus four 15 s timeouts). Its NET_DOWN circuit trips only after a read fails on the
connection through all four tries; intermittent timeouts (some reads answer) never trip it, and the child-process steps start without it. On hours with network timeouts the tick reaches fwd_desk at or after its 42-minute deadline and `run_child` refuses to
start it (`TimedOut("not started: ... past the 42-minute deadline")`); `health.json` shows it at 02:48:31, one second past a 02:06:30 tick's deadline.
The same overrun holds the runners' lock ~30 minutes an hour (E16). Proposed change (I may not edit fund_tick.py; for the main agent):
```python
# right after isolated("hl_core_exec", hl_core_exec): the recorders first, on their own allowance, never cut by the deadline
def fwd_record():
    return run_child("fwd_record", "import json; from apex import fwd_desk; print(json.dumps(fwd_desk.record(), default=str))",
                     10 * 60, own_allowance=True)
isolated("fwd_record", fwd_record)
# and in apex/fwd_desk.tick: skip record() when fwd_record already ran this hour (a marker file with the hour), so the last step only learns.
```
Also: run the retired and paper-only stack books (stack, stack_c, stack_n, stack_max, stack_all, stack_best, stack_dyn, stack_combo, stack_lab)
every other hour or behind a 20-minute shared budget, and give `venue_funding` the same early slot. Better still: move recorders to their own
scheduled task at HH:02.

Other data points: holes are excluded, never filled (contract rule 3; the fixed cases are in DATA_CONTRACTS); funding interval changes are
read per symbol by venue_recorder; symbol changes and survivorship are not checked here (need `data/`).

## 8. Could not verify here (exact PC commands, from the repo root)

1. Real data contracts and the tape's connection log for the 11-19 hole:
   `python -m apex.data_contracts` then
   `python -c "import json,glob;[print(l.strip()) for f in sorted(glob.glob('data/hl/tape_conn/2026-11-1[89].jsonl')) for l in open(f)]"`
   and `type logs\hl_recorder.log | findstr /C:"2026-11-19 1"` (E14: was the recorder running, and did connect hang?).
2. The tick's step timings: `findstr /C:"fund tick" /C:"timed out" /C:"killed at" logs\fund_tick.log` for 2026-11-20/21 (E13).
3. The stress module on real history (replaces section 5): `python -m apex.stress_committee run --workers 8`.
4. The DST sweep at 200 seeds with the drafted fixes applied on a branch: `set APEX_DST_SEEDS=0-199&& python -m pytest -q -p no:cacheprovider tests/sim/test_dst.py -k sweep`.
5. The ledger check's real request rate (E08): `python -m apex.fund.ledger_verify --online` with a counter, or count lines in `reports\ledger_online\<day>.txt`.
6. Testnet experiments (owner's go): a reduce-only IOC close with a reduce-only stop resting (E03, expected to work as today's passes do); a
   reused cloid (DST-4 / L10); a stop whose trigger the price gaps past by more than 10 % (RC 1.2).
7. Nightly connectivity (E11): `findstr /C:"TESTNET NOT STARTED" state\testnet\loop.log` over a week, and a `Test-NetConnection api.hyperliquid.xyz -Port 443` every 5 minutes overnight.

## 9. Seen elsewhere (not my area)

- `apex/fund/ledger_verify.py` is unmetered (E08): ledger workstream.
- The 12 paper stack books run every hour in the live tick although several are retired or paper-only; ops/strategy decision.
- `HARD_CAP_USD = 5_000` (`mainnet.py:63`) and the `limits` readiness item: a $100k-$205k book is a code change, and the 0.5 % / 10 % / 3 % limits
  were sized for $5k; go-live checklist item.
- The mainnet loop is never restarted after a reboot (by design: the key launcher); the server's compose file must restart it.
- GPT's research note ("promotion after two scored days") was not checked by me.

## 10. Commits, tests, counts

Commits on `audit_exec`: e96f5ef (E01), f1aa823 (E07), dc5ab1e (tests for E02-E06, pending fixes, worst-week script), 8abb918 (DST harness
fsync on Windows, E17 test), and this file.
Tests: `tests/test_audit_stress.py` 5 failed before E01, pass after. Baseline 0a36ecc, `test_stress_committee.py test_oms_review.py test_mainnet.py
test_exch_stops.py`: 111 passed, 11 xfailed; HEAD of audit_exec, the same plus `test_audit_stress.py test_audit_exec.py`: 118 passed, 16 xfailed
(L4 un-xfailed; the 6 new xfails each fail on their own assertion with --runxfail). Mainnet/stops/live-path group after E07: test_mainnet*.py,
test_exch_stops.py, test_testnet_exch_stops.py, test_ops_laneE1_review.py, test_version_guard.py, test_batch_orders.py, test_testnet_check.py,
test_testnet_order_path.py all pass; DST sweep: seeds 0-3 passed (live code untouched then), mainnet seeds 1-23 (odd) passed after E07 and with each draft applied.
Full suite here (Linux, 3 workers, after E01/E07 and the E02-E06 tests, before 8abb918): **5 failed, 3,838 passed, 28 skipped, 16 xfailed** in 21:45.
The 5 failures fail identically on the untouched baseline 0a36ecc (checked): test_fullrate (sockets), test_oi_div, test_make_lock (lock vs this
environment's installed packages), test_tape_io x2 (pandas version): environment, not code. The PC's own run of ce2f50a: 1 failed (DST seed 3,
explained above), 3,782 passed.
Counts (new findings E01-E17): critical 1 (E11), high 6 (E01 fixed, E02, E03, E05, E13, E17; prior M1, M3, RC 1.3 and the RC funding stop re-ranked high in section 3),
medium 8 (E04, E06, E08, E09, E10, E12, E14, E15), low 2 (E07 fixed, E16).
