# APEX system map, verified in code (audit workstream "system", 2026-11-21)

Every line below was read in the code at the audit baseline (PC HEAD ce2f50a) or measured on the read-only `state/` snapshot of
2026-11-21 03:00 UTC. Where a claim is inferred rather than read, it says so. Clock: UTC. The PC runs in Bali (UTC+8, whole hours, so
Task Scheduler's local minutes equal UTC minutes).

## 1. One hour, from raw data to the ledger line and the app

```
                 PUBLIC DATA (no keys)                                           OWNER (phone / PC browser)
  Hyperliquid ws + info API, Binance premium files, outcome markets                     |  Control Center (apex/app, 127.0.0.1:8765,
        |                                                                               |  Tailscale for phones). Controls only via
        v                                                                               |  apex/app/controls.py -> operator files:
  [APEX recorder task]  apex.hl_recorder run  -> data/hl/tape/<kind>/<day>/<HH>.csv.gz   |  HALT, FLATTEN, gear.txt, runner.txt, FORCE,
  [keepalive loops]     hl_outcomes trades/record, fullrate (opt-in)                     |  RESTART, mainnet/config.json, ARMED (arm()),
  [paper tick HH:01:30] scripts/paper_tick.py -> data/live_hl, state/crypto_book         |  research_queue.txt, jobs (tests, research)
        |                                                                               v
        v                                                                        state/** operator files
  =================== scripts/fund_tick.py, task "APEX fund", HH:06:30, 45-min task limit, 42-min internal deadline ===================
   1 beat("tick")                          state/app/beat_tick.json (+ outside heartbeat ping)
   2 hl_limits + 11 stack *_limits          limits-only passes: drawdown/day stops on every paper runner (stack_max_1k only if runner.txt)
   3 mainnet_quiet                          quiet_alert.backstop(): checks the armed loop only if the quiet_alert loop is down
   4 fund                                   older fund cycle (paper FundVenue) -> state/fund/state.json, decisions.jsonl, health.json
   5 shadow, macro (due 20 h), hl_books (due 20 h)  -> state/fund/hl_shadow/*_targets.json  (PURE targets; whole-or-nothing write)
   6 hl_core_exec.hourly()                  hl_core paper (testnet only if APEX_HL_CORE_TESTNET)
   7 unlocks, estate (budget 120 s)          state/fund/estate*/  (bayes_band, chassis, superatr sleeves the stacks read)
   8 stack, stack_c, stack_n, stack_max, stack_max_1k, stack_all, stack_best, stack_dyn, stack_combo   paper runners (stack_exec.run)
   9 profit_lock, mainnet_readiness (-> state/mainnet/readiness.json), notices, stack_lab, stack_core
  10 alloc_shadow, ledger_recon (00 UTC only), whale_exit, copy_book, ledger_band_targets
  11 ledger  (own process, own 15-min allowance)  -> state/ledger/ledger.jsonl + anchors/ (DigiCert, Sectigo RFC 3161; 4 OTS calendars)
  12 hl_outcomes, outcome_taker, hl_xyz (due 20 h), statarb, xyz_orb, tape_lab, execution_audit, testnet_gap
  13 committee, memo (off unless APEX_COMMITTEE_PROVIDER), latency, venue_funding, shocks
  14 hl_health (record_clock + alerts), heartbeat, daily_summary, llm_desk
  15 fwd_desk  (whatever is left of the 42 minutes; has not completed since 2026-11-20 ~09:25)
  ================================================================================================================================
        |  targets files, estate bars, macro summary, dynamic allocation
        v
  [stack_testnet --loop, HH:20, keepalive]  one_pass -> stack_exec.run(venue=StackTestnetVenue) for runner.txt (stack_core today)
  [mainnet --loop, HH:25 full + every 5 min] (owner's window "APEX Mainnet.bat"; NOT armed; never auto-started)
  [fast_watch --loop, every 5 min at :20 s, skips :05-:09]  limits-only passes on paper + the testnet copy
        |
        v   inside stack_exec.run / mainnet one_pass, in order:
        targets -> sleeves/weights (stack_exec) -> review(): gross, per-coin, turnover caps -> margin fit (stack_exec fit_margin;
        no-op without the hedge) -> order gate (order_gate.py: 200/cycle, 1,200/day, 40 % of equity an order; reductions never blocked)
        -> desk/execution.py (ccxt "market" = IOC limit at mid +/- 0.5 %, 100 bp open band, client id sha256(cycle|coin|leg)[:32])
        -> mainnet only: sent_cloids.jsonl appended + fsynced BEFORE the order (inflight.append_lines)
        -> exch_stops.py (reduce-only stop-market tpsl "sl", 20 % from mid; on in state/mainnet/config.json today)
        -> hl_core_exec.check_halt: drawdown / day stops (second read 20 s later), HALT, FLATTEN -> risk.json (write_durable)
        -> reconcile.py on start (report only) ; ledger_recon daily 00 UTC (testnet journal vs venue fills, alert line only)
        -> journal.jsonl append (no fsync: a power cut can tear the last line, DST-5)
        v
  App reads state/** every few seconds (paper_venue.json, journals, testnet_status, health.json, readiness.json, ledger tail)
  Keepalive (every 15 min + boot): restarts loops, launches ledger_verify --online daily (01 UTC), evidence_backup --push --if-due (02 UTC)
```

What the ledger is and is not (verified): it holds two **paper** books, `hl_core` and `full_stack_b` (ledger.py:54-76), recomputed
from public mids, funding and books. It does not hold the testnet account, the `stack_core` runner the testnet and the pilot follow,
or any mainnet fill. The app shows the ledger's line count and last time (app/data.py:942-957), not its returns; the app's performance
figures come from the runners' `paper_venue.json`, the journals and the testnet account. On 2026-11-21 the ledger board gave hl_core
+2.63 % and full_stack_b +1.29 % since 2026-11-08; the rebuilt scored records over the same days give +2.30 % (to 11-20) and +1.10 %
(to 11-19): consistent, given the different end dates.

## 2. Processes, scheduled tasks and loops

| Name | How it starts | Schedule | Holds a key | Lock | After a reboot | Source |
|---|---|---|---|---|---|---|
| APEX keepalive (`scripts/keepalive.ps1`) | Task, S4U (logged off ok), restart 3x | boot +2 min, every 15 min from install +2 min; 10-min limit, IgnoreNew | reads `state/testnet/run.ps1`, passes the testnet key by environment to the loops it starts | none (each loop's singleton) | runs at +2 min | install_all_tasks.ps1:116-121 |
| APEX fund (`scripts/fund_tick.py`) | Task, S4U, pythonw | hourly HH:06:30, StartWhenAvailable, 45-min limit, IgnoreNew, RestartCount 1 | no (unless the owner set testnet variables at user level: not verifiable here) | `state/fund/tick.lock` (O_EXCL, stale after 50 min) | next HH:06:30, or at once if a start was missed | install_all_tasks.ps1:123-127; fund_tick.py:27, 136-148 |
| APEX recorder (`apex.hl_recorder run`) | Task, S4U | boot +1 min, retried every 5 min, no time limit | no | singleton | +1 min | install_all_tasks.ps1:131-135 |
| APEX crypto paper book (`scripts/paper_tick.py`) | Task, S4U | hourly HH:01:30, 30-min limit | no | `state/crypto_book/tick.lock` (stale 35 min) | next HH:01:30 | install_all_tasks.ps1:151-155; paper_tick.py:30 |
| APEX Control Center (`apex.app`) | Task at boot +1 min, and keepalive if port 8765 is closed and no `APP_OFF` | continuous | no (owner token in state/app) | the port | +1 min | install_all_tasks.ps1:160-164; keepalive.ps1:242-252 |
| APEX time sync (`w32tm /resync`) | Task, SYSTEM | boot +3 min, hourly | no | - | +3 min | install_all_tasks.ps1:167-169 |
| APEX outcomes / outcome trades / fullrate | Optional tasks (logon trigger) switched to S4U; keepalive also starts the outcome feeds | continuous | no | singleton | via keepalive | install_outcomes_task.ps1; keepalive.ps1:184-197 |
| `apex.live.stack_testnet --loop` | keepalive, if `run.ps1` sets the 3 variables | one pass at HH:20; on a network fallback retries every 300 s up to 8 times, then exits for a fresh process | **testnet key** (env) | singleton `stack_testnet` + runners' `state/hl_core_exec/.lock(.os.lock)` | within 15 min (keepalive) | stack_testnet.py:2182-2243; keepalive.ps1:206-212 |
| `apex.live.fast_watch --loop` | keepalive (with the testnet identity) | every 5 min at :20 s, skips HH:05-:09 | **testnet key** (env) | singleton + runners' lock | within 15 min | fast_watch.py:41-43 |
| `apex.live.quiet_alert --loop` | keepalive, always | every 60 s; ntfy dead-man refreshed every 15 min, fires after 35 min | no | singleton | within 15 min | quiet_alert.py:82-95 |
| `apex.live.twin_exec --paper --loop` | keepalive if `state/twin_exec/RUN` | continuous | no | singleton | within 15 min | keepalive.ps1:201-203 |
| `apex.fund.ledger_verify --online` | keepalive, once a day after 01 UTC (file per day) | daily | no | - | next keepalive after 01 UTC | keepalive.ps1:217-223 |
| `scripts/evidence_backup.py --push --if-due` | keepalive after 02 UTC; due until the day's push succeeds, hourly retries | daily | the PC's git login | `state/locks/evidence_backup.lock` | next keepalive | keepalive.ps1:229-236 |
| `apex.live.mainnet --loop` | **only** the owner: "APEX Mainnet.bat" -> `state/mainnet/run.ps1` (console window) | full pass HH:25, limits every 5 min | **mainnet agent key** (env of that window) | `state/mainnet/.lock` + singleton `mainnet` | **does not come back** (by design); positions unmanaged except exchange stops | APEX Mainnet.bat; mainnet.py:112-115 |
| Control Center jobs (`tests_all`, `research_queue`, studies, `git_push`, `keepalive`) | owner clicks | ad hoc; tests_all ~40 min | no (job env strips testnet variables, controls.py `_job_env`) | per job id while the app lives | gone | controls.py:369-470 |
| Server (not rented): `recorder`, `tick` (`scripts/hl_tick.py --loop`), `watch`, `outcome-trades`, `outcome-books`, `quiet-alert`; profiles `mainnet`, `app`, `twin`, `fullrate` | docker compose, `restart: always` | tick: one pass, then sleep to the next HH:06:30 | tick and watch: testnet key from `deploy/.env`; mainnet: `/etc/apex/mainnet.env` | as on the PC (OS locks work across containers on one host) | Docker restarts them; `owner` (chown) only on `up` | deploy/compose.yml |

## 3. File handoffs (state/)

"Torn" = what a power cut or kill mid-write leaves. "Twice" = two writers or a second write in the same period.

| File | Writer(s) | Readers | Format | Missing | Stale | Torn / half-written | Written twice |
|---|---|---|---|---|---|---|---|
| `fund/hl_shadow/hl_core_targets.json`, `stack_*_targets.json`, `trend_targets.json`, `ml_targets.json` | `hl_shadow.save_targets` (hl_books step) | stack_exec runners, hl_core_exec, testnet copy, mainnet (through stack_exec.run), ledger (hl_core, stack_b) | JSON `{as_of, capital: 0, ...}` | runner waits ("first start waits", stack_exec.py:1490) | as_of + 1 d older than 48 h: book held, cuts allowed (hl_core_exec.py:166-168). **Refresh time drifts (Y06): a new day reaches the book 1-35 h after the close** | impossible: tmp + fsync + replace (hl_shadow.py:749-756); no `replace_retry`, so a reader holding it on Windows fails the step and the old file stays | idempotent (same inputs, same file) |
| `fund/estate/*`, `estate_marks/*`, `estate_shadow/summary.json` | estate_shadow (hourly, 120-s read budget) | stack runners' bayes_band/chassis/superatr sleeves | parquet + JSON | sleeve contributes nothing | stored bars stand in | `write_parquet_atomic` | appended only once final |
| `fund/macro_shadow/summary.json` | macro_shadow (due 20 h; PC only, not in hl_tick) | stack_exec (96 h limit) | JSON | macro sleeve off | > 96 h: off. **On the server it is never refreshed** | atomic | - |
| `fund/dynamic/allocation.json`, `allocation_history.jsonl` | dynamic.allocate | stack_dyn, stack_combo | JSON / JSONL | not read | one decision a UTC day | atomic | once a day |
| `hl_core_exec/<runner>/risk.json` (+ `.bak`) | hl_core_exec `_save` = `write_durable` | the same runner, fast_watch, app | JSON `{peak, day, day_start, tripped, real}` | new peak from now | - | `.bak` used; both unreadable: sticky trip (paper/testnet); mainnet: first pass holds, second writes HALT (mainnet.py:1447-1486) | under `state_lock`: no |
| `hl_core_exec/<runner>/journal.jsonl` | hl_core_exec.cycle (append, **no fsync**) | app, testnet_gap, ledger_recon, throttle (stack_core reads the paper journal) | JSONL, one record per cycle | - | - | last line torn on a power cut (DST-5) | the cycle id is per hour; a second pass in the hour re-sends ids (DST-4) |
| `<runner>/testnet/owned.json` | stack_testnet.save_owned (`hx._save`, durable) | the copy's start check | JSON client ids + holdings | the copy refuses an account holding anything | - | `.bak` | DST-1: late-listed fills make it refuse the pass's own fills |
| `<runner>/testnet/*` (fills, status, stuck_exits, no_book, handoff, funding, resting_closes, inflight) | stack_testnet | app, reconcile, quiet_alert (beats) | JSON/JSONL | - | - | durable writes; inflight append fsync | - |
| `hl_core_exec/fast_watch.json`, `<runner>/last_fast.json`, `funding_stop.json` | fast_watch | hl_status (alerts after 20 min), stack_exec | JSON | alert | > 20 min: alert | durable | - |
| `hl_core_exec/.lock`, `.lock.os.lock` | stack_exec.state_lock (hourly passes, testnet copy, fast watch) | keepalive RESTART, pc_handover | token + OS byte lock | free | token refreshed each phase; stale 30 min for old-code tokens | released with the process | the lock |
| `hl_core_exec/margin_modes.json`, `usdc_rates.json` | stack_exec | stack_exec | JSON | refetched | 24 h / daily; failed read keeps the last | durable | - |
| `mainnet/config.json` | app (Go live) | mainnet loop, mainnet_start, readiness | JSON (runner `stack_core`, cap 5,000, exch_stops **on**, by weight, 0.5 % a leg in the snapshot) | defaults (mainnet.py:81) | - | `.bak` kept by the app | owner only |
| `mainnet/ARMED` | `mainnet.arm()` after the arm phrase and readiness | loop (every pass), quiet_alert, mainnet_start, readiness | JSON `{at, by, cap_usd, runner, host}`, **not signed** (Y07) | not armed: loop exits | - | durable | a copy from another machine is refused by host (armed_elsewhere) and on a server by the pin (`ARMED.host`) |
| `mainnet/HALT`, `mainnet/book/FLATTEN`, `<runner>/HALT`, `FLATTEN` | controls.py `_flag`; mainnet writes HALT itself on foreign fills / a damaged risk.json | the loops every pass | presence; first line is the reason | no halt | - | presence decides | idempotent |
| `mainnet/sent_cloids.jsonl` | mainnet, appended and fsynced **before** each order | foreign-fill check (7 days) | JSONL with header `{since}` | foreign-fill check counts only after `since` | lines > 7 d dropped | a torn last line is closed before the next append (inflight.py:45-64) | ids are idempotent at the venue |
| `mainnet/alive.json` | mainnet one_pass at the END of a completed pass (under HALT too) | quiet_alert | JSON `{ran, status, full}` | "quiet" after 12 min when armed | same | durable | - |
| `mainnet/readiness.json`, `dry_run.json` | mainnet.readiness (tick step `mainnet_readiness`, the loop, the app) | app | JSON items | app shows "not checked" | rewritten hourly | durable, own tmp name | two writers made safe by unique tmp names (mainnet.py:193-197) |
| `mainnet/quiet_alert.json` | quiet_alert loop / tick backstop | itself | JSON | fresh episode | - | tmp + replace | loop and tick backstop never both (backstop only when the loop's lock is free) |
| `mainnet/server_key.json`, `ARMED.host` | deploy/mainnet_start.py | readiness (`key_in_place`), mainnet_start | JSON, no key | key step red / not pinned | - | tmp + replace | per host |
| `fund/health.json` | fund_tick `write_health`, `note_step` (tmp + replace, **no fsync, no replace_retry**), hl_status.record_clock (write_durable), hl_tick note_step | hl_status, app, mainnet readiness (clock) | JSON | treated as no errors | `clock` measured only when the tick reaches hl_health (~38 min in) | can be lost on a power cut (no fsync) | read-modify-write by steps of one process: no race on the PC |
| `fund/hl_tick.json` (server) | hl_tick.once | container healthcheck | JSON `{started, at, failed, steps_s, total_s}` (steps_s since Y02) | unhealthy | > 2.5 h: unhealthy | tmp + replace | - |
| `fund/tick.lock`, `crypto_book/tick.lock` | fund_tick, paper_tick | the same | "<pid> <time>" | free | stale after 50 / 35 min | O_EXCL create | the lock |
| `app/beat_tick.json`, `beat_testnet.json` | alert_config.beat (tick start, testnet loop) | quiet_alert `_loops` (quiet after 2.5 h) | JSON `{at, pid}` | that loop is not watched | alert once | durable | - |
| `app/research_queue.txt`, `app/jobs/*.json/.log` | app | research_jobs, app | text / JSON | nothing queued | job records stay "running" unless they are the newest of their kind (57 tests_all, 44 git_push stuck) | atomic | - |
| `app/backup_status.json` | evidence_backup | hl_status, app | JSON (contract in the script) | "never" | > 26 h: alert | atomic | lock file |
| `testnet/run.ps1` | owner | keepalive (3 `$env:` lines) | PowerShell, **plaintext key** | copy not started | - | - | - |
| `testnet/runner.txt`, `gear.txt`, `FORCE`, `RESTART`, `EXIT_ESCALATE`, `EXCH_STOPS` | controls.py | keepalive, stack_testnet | text / presence | defaults | - | small writes | FORCE: consumed only by `one_pass` (the PC loop); the server's tick path never consumes it (Y12) |
| `HANDED_OVER.json` | deploy/pc_handover.ps1 | keepalive, install_all_tasks, evidence_backup | JSON | PC runs everything | - | `[IO.File]::WriteAllText` | re-saved after each task disabled |
| `app/INSTALLING`, `app/APP_OFF` | install_deps.ps1, the app | keepalive | presence / "<pid> <time>" | - | INSTALLING honoured 30 min without a live pid | - | - |
| `ledger/ledger.jsonl` | ledger.run (fund_tick step 11; server hl_tick only when primary since Y03), `registry_change` by hand | ledger_verify, app (tail), hl_status (ledger.health), evidence copy | canonical JSON lines, `prev` hash chain | genesis written | > 2 h: alert ("cannot be recorded afterwards") | the writer moves a torn tail to `ledger/torn/` and records it in the next line (ledger.py:162-178, 477-478) | `.writer.lock` (one writer per machine); **two machines fork it** (Y03) |
| `ledger/anchors/<seq>.<tsa>.tsr / .ots` | ledger.stamp / upgrade | ledger_verify | DER / OTS | line unproven (counts as loss only) | OTS upgraded after 3 h | `write_whole` (fsync + replace) | per seq |
| `ledger/inputs/*.gz`, `genesis.json` | ledger.archive; ledger_verify.pin_genesis (first verify) | ledger_verify | gzip blobs by hash; `{hash, t, pinned}` | genesis pinned on first verify (2026-11-19 here, 11 days after line 0) | - | `write_whole` | the pin is local: whoever rewrites the ledger can rewrite it (Y10) |

## 4. Docs and code that disagree

| Doc says | Code / data says | Where |
|---|---|---|
| The testnet copy runs at HH:20 "after fund_tick's paper pass has begun, so the hour's targets are fresh" | On a rebuild hour the targets are written ~15 min into the tick: 2026-11-21 targets at 02:21:45, testnet pass 02:20:00-02:20:45 on the old ones | stack_testnet.py:2182; snapshot mtimes |
| Daily targets are "rebuilt when 20 h old" (GROUND_TRUTH 3), decisions "at day D's close" (GROUND_TRUTH 2) | The rebuild time drifts ~4 h a day; new as_of first used 1-35 h after the close (Y06) | hl_shadow.py:759-764; journals |
| quiet_alert: "Under HALT the loop does not check limits by design", watch paused | mainnet.one_pass checks limits under HALT since 2026-11-18 and writes alive.json | quiet_alert.py:13-15 (fixed, Y01); mainnet.py:1331-1333, 1441 |
| GROUND_TRUTH 3: ledger "one line per hour" | 259 lines in 13.0 days: 54 of ~312 hours have no line (16 gaps over 1.6 h, the longest 14.0 h) | ledger.jsonl |
| Control Center job "Full test suite ... about 3 minutes" | 2255-2410 s (37-40 min) in the job logs | controls.py tests_all; state/app/jobs/*tests_all.log |
| deploy/README "What must land in code first" item 3: hl_tick lacks stack_best/dyn/combo | hl_tick has them now; it still lacks stack_all, macro, alloc_shadow, ledger_recon, statarb, shocks, venue_funding, ledger_band_targets, testnet_gap, committee/memo/llm_desk, whale_exit, copy_book, the older fund cycle | scripts/hl_tick.py:294 |
| deploy/README "start the five services", drill 2 "all five services" | six continuous services since the quiet-alert service (2026-11-18) | deploy/README.md, compose.yml |
| deploy/README: the tick "owns" the server's testnet pass, as the PC's loop does | On the server the copy runs from `stack_exec.hourly()` inside the tick: no FORCE handling, no 5-minute network retry, no `beat("testnet")`, timing ~HH:07-HH:25 instead of HH:20 | stack_exec.py:1495-1497 vs stack_testnet.py:2126-2160, 2234 |
| Handover: "carry_timing (HL_EDGE 132) ... its holdout opens once, queued now" | `reports/carry_timing_holdout.json` ran 2026-11-21T02:39:07, `holdout_status: opened`, `pass: false` (seven-tranche max drawdown 10.11 % > 10 %; DSR 0.087 at 302 trials) | reports/carry_timing_holdout.json |
| GROUND_TRUTH 4 / HL_EDGE 109: pilot carry 3x, exchange stops off by default | Snapshot `state/mainnet/config.json`: `exch_stops: true`, `exch_stop_by_weight: true`, leg loss 0.005; readiness "carry at 1.50x" | state/mainnet/config.json, readiness.json |
| Recovery: `apex.recovery` described as the backup of "critical state" (CONTROL_ACCEPTANCE) | Its default set omits `state/mainnet`, `state/app` and `state/testnet` (Y16) | apex/recovery.py:21-22 |
